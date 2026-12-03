import { useState } from 'react';
import { Badge, ModelServerLine, QualificationTable, UnavailableConfiguration, hasData, toAvailability, useAsync, useCapabilities, useExecution, useProvider, whyNot } from '../../core';

const REASON_WORDS: Record<string, string> = {
  already_configured: 'This folder already has a Kriya configuration, so nothing was changed. Kriya never overwrites one.',
  unwritable: 'Kriya could not write to this folder. Check that you can create files in it, then try again.',
  model_not_qualified: 'The recommended models are not qualified on this computer right now, so nothing was written. Start the model server (Ollama), or qualify the models, then try again.',
};

/** Skills a run in this folder would see once it is configured. The recommended profile has no `skills` section (pinned by tests/test_kup_project_init.py), so the
 * folder's answer today is the answer after setup: Kriya's own read-only catalog, not a list kept here. */
function SkillsPreview({ workspace }: { workspace: string }) {
  const provider = useProvider();
  const list = useAsync(`setup-skills:${workspace}`, async (signal) => toAvailability(await provider.skillsList(workspace, signal)), { state: 'loading' });
  const note = whyNot(list, 'Skills');
  let body;
  if (note || !hasData(list)) body = <span className="muted small">{note}</span>;
  else if (!list.data.available) body = <UnavailableConfiguration reason={list.data.unavailable_reason} />;
  else if (list.data.items.length === 0) body = <span className="muted small">No Skills are installed.</span>;
  else body = (
    <span>
      {list.data.items.map((s, i) => <span key={s.id}>{i ? ', ' : ''}{s.name}{s.verified ? '' : ' (unverified)'}</span>)}
      <div className="muted small">Kriya picks from these for each run, from the goal and the project; there is no manual selection.</div>
    </span>
  );
  return <div data-testid="setup-skills"><dt className="muted small">Skills</dt><dd>{body}</dd></div>;
}

/**
 * Configure Project (DESKTOP-ONBOARDING-001). A folder with no configuration file is offered Kriya's qualified profile. What the card shows is Kriya's own
 * `project.recommendation` answer - the profile, its exact document and whether its models are qualified here now - never the built-in defaults the folder would
 * otherwise run on. Creating it asks the host, which asks Kriya, which assesses the models AGAIN and writes its own document (the request carries no setting). The
 * settings it creates are operator-controlled, so the ordinary configuration approval follows: this card never approves anything. A backend without the operation is
 * said to be one; nothing is shown as recommended then.
 */
export function ProjectSetupCard({ workspace, onCreated }: { workspace: string; onCreated(): void }) {
  const ex = useExecution();
  const provider = useProvider();
  const caps = useCapabilities();
  const supported = caps.has('op:project.recommendation');
  const [nonce, setNonce] = useState(0);
  const rec = useAsync(supported ? `setup-recommendation:${workspace}:${nonce}` : null, async (signal) => toAvailability(await provider.projectRecommendation(workspace, signal)), { state: 'loading' });
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<{ code: string; message: string; reason: string | null } | null>(null);
  const create = async () => {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    const result = await ex.initializeProject();
    setBusy(false);
    if (result.initialized) { onCreated(); return; }
    setFailure({ code: result.code ?? 'HOST_ERROR', message: result.message ?? 'Kriya did not create the configuration.', reason: result.reason });
    setNonce((n) => n + 1); // the answer may have changed (a model stopped, a file appeared): ask again
  };
  const data = hasData(rec) ? rec.data : null;
  const blocked = data !== null && !data.can_initialize;
  return (
    <section className="ck-state ck-setup-card" aria-label="Project setup" data-testid="project-setup">
      <div className="ck-action-head"><strong>Configure this project</strong><Badge tone="info">Recommended</Badge></div>
      <p style={{ margin: '4px 0' }}>This folder has no Kriya configuration yet. Configure it with the settings Kriya recommends for local models: qualified models, the governed workflow, contained execution and changes held for your approval. Until then, a run here uses Kriya&apos;s built-in defaults, and only when those models are qualified on this computer; otherwise Kriya refuses to start it.</p>
      {!supported ? (
        <p className="muted small" role="note" data-testid="setup-unsupported">This Kriya backend cannot show the recommended configuration before it is created (it predates that check). Create Project Configuration still checks that the models are qualified on this computer before it writes anything.</p>
      ) : data === null ? (
        <p className="muted small" role="status">{rec.state === 'loading' ? 'Checking the models Kriya would configure…' : whyNot(rec, 'The recommended configuration')}</p>
      ) : (
        <>
          <dl className="ck-setup-facts" aria-label="What setup applies">
            <div><dt className="muted small">Model</dt><dd className="mono">{String(data.summary.model ?? '')}</dd></div>
            <div><dt className="muted small">Fallback</dt><dd className="mono">{Array.isArray(data.summary.fallback_models) && data.summary.fallback_models.length ? data.summary.fallback_models.join(', ') : 'none'}</dd></div>
            <div><dt className="muted small">On this computer</dt><dd data-testid="setup-qualification">{data.qualified ? <Badge tone="ok">qualified</Badge> : <><Badge tone="warn">not qualified</Badge> <span className="small">{data.problems.join('; ')}</span></>}</dd></div>
            <div><dt className="muted small">Model server</dt><dd><ModelServerLine rec={data} /></dd></div>
            <div><dt className="muted small">Execution</dt><dd>Contained ({String(data.summary.contained_execution ?? 'container')}); time budget {String(data.summary.time_budget_seconds ?? '?')} s</dd></div>
            <div><dt className="muted small">Network</dt><dd>Local only; live web lookup off</dd></div>
            <div><dt className="muted small">Changes</dt><dd>Require your approval<div className="muted small" data-testid="setup-changes-help">Kriya prepares changes first. You review the proposed diff before they are accepted into the project.</div></dd></div>
            <SkillsPreview workspace={workspace} />
          </dl>
          <details className="ck-tech">
            <summary>Model qualification and the exact settings that will be written</summary>
            <QualificationTable rec={data} />
            <p className="muted small" data-testid="setup-advanced">Create Project Configuration writes this <span className="mono">{data.file}</span> into the folder. You review the protected settings and approve them before Kriya uses them; changing a protected setting later asks for approval again.</p>
            <pre className="mono small" data-testid="setup-document" style={{ whiteSpace: 'pre-wrap', maxHeight: 320, overflow: 'auto' }}>{data.document}</pre>
          </details>
          <p className="muted small">{data.note}</p>
        </>
      )}
      {failure ? <div className="ck-state" role="alert"><strong>The project was not set up</strong> {failure.reason && REASON_WORDS[failure.reason] ? REASON_WORDS[failure.reason] : failure.message} <span className="muted small">({failure.code}{failure.reason ? `: ${failure.reason}` : ''})</span></div> : null}
      <div className="ck-runbar-head">
        <button type="button" className="ck-primary" disabled={busy || blocked} onClick={() => { void create(); }}>{busy ? 'Creating…' : 'Create Project Configuration'}</button>
        {blocked ? <span className="muted small" data-testid="setup-blocked"> {data.existing_configuration ? `This folder already has ${data.existing_configuration}.` : 'The recommended models are not qualified on this computer; start the model server or qualify the models.'} <button type="button" className="ck-quiet" onClick={() => setNonce((n) => n + 1)}>Check again</button></span> : null}
      </div>
    </section>
  );
}

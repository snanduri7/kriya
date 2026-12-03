import { useState } from 'react';
import { Badge, type BackendProvenance, type UseBundledBackendResult, KeyValue, ModelServerLine, Panel, QualificationTable, hasData, toAvailability, useAsync, useCapabilities, useCapabilitiesState, useProvider, whyNot } from '../../core';

/**
 * "This computer" (DESKTOP-ONBOARDING-001): what Kriya reports with no project open - the backend the application runs (capabilities identity) and,
 * when the backend offers project.recommendation, the model server and whether the models Kriya recommends are qualified here. Nothing is guessed:
 * an older backend without the operation is said to be one, and no model is shown as recommended or ready.
 */
export function HostStatus() {
  const provider = useProvider();
  const caps = useCapabilities();
  const capsState = useCapabilitiesState();
  const supported = caps.has('op:project.recommendation');
  const rec = useAsync(supported ? 'host-recommendation' : null, async (signal) => toAvailability(await provider.projectRecommendation(undefined, signal)), { state: 'loading' });
  const identity = hasData(capsState) ? (capsState.data.identity as { kriya_version?: string | null; commit?: string | null; build_provenance?: string | null }) : null;
  const backend = capsState.state === 'loading' ? 'Asking Kriya…'
    : identity ? `Kriya ${identity.kriya_version ?? 'unknown version'}${identity.commit ? ` (commit ${identity.commit.slice(0, 7)})` : ''}`
    : `Not reachable: ${whyNot(capsState, 'the backend') ?? 'no identity reported'}`;
  let models: React.ReactNode;
  if (!supported) models = <p className="muted small" role="note" data-testid="recommendation-unsupported">This backend does not report model readiness without a project (it predates the readiness check). Open a project to see its readiness; Create Project Configuration still checks the models before writing anything.</p>;
  else if (!hasData(rec)) models = <p className="muted" role="status">{rec.state === 'loading' ? 'Checking the model server and the qualified models…' : whyNot(rec, 'Model readiness')}</p>;
  else models = (
    <>
      <KeyValue items={[
        ['Model server', <ModelServerLine key="ms" rec={rec.data} />],
        ['Recommended models', rec.data.qualified ? <span key="q"><Badge tone="ok">qualified on this computer</Badge></span> : <span key="q"><Badge tone="warn">not qualified on this computer</Badge> <span className="muted small">{rec.data.problems.join('; ')}</span></span>],
      ]} />
      <QualificationTable rec={rec.data} />
    </>
  );
  return (
    <Panel title="This computer">
      <KeyValue items={[['Kriya backend', <span key="b" data-testid="backend-identity">{backend}</span>]]} />
      <BackendSource provenance={provider.backend()} switchToBundled={provider.useBundledBackend} />
      {models}
      <p className="muted small">Skills depend on a project&apos;s configuration: open or create a project to see the Skills it would use (Project → Skills).</p>
    </Panel>
  );
}

/** Where the backend comes from (self-contained application, owner GO 2026-12-03): host facts only. An operator override shows its path and, when the bundled
 * backend verified, the ONE way back to it - the host asks for a native confirmation, backs up its settings and restarts Kriya; the renderer names nothing. */
export function BackendSource({ provenance, switchToBundled }: { provenance: BackendProvenance | null; switchToBundled: (() => Promise<UseBundledBackendResult>) | null }) {
  const [state, setState] = useState<{ busy: boolean; result: UseBundledBackendResult | null }>({ busy: false, result: null });
  if (!provenance || provenance.source === 'development') return null;
  const b = provenance.bundled;
  const bundledText = b === null ? 'not verified yet'
    : b.available ? `${b.versionLine ?? 'Kriya'} · Python ${b.python ?? 'unknown'} · signature ${b.signature ?? 'unknown'} · verified against its manifest`
    : `cannot be used: ${b.problem ?? 'unknown reason'}`;
  const source = provenance.source === 'bundled'
    ? <span key="s" data-testid="backend-source">{b?.available ? <Badge tone="ok">bundled with Kriya</Badge> : <Badge tone="warn">bundled backend unavailable</Badge>}</span>
    : <span key="s" data-testid="backend-source"><Badge tone="info">set on this computer</Badge> <span className="muted small">{provenance.override}</span></span>;
  const run = async () => {
    if (!switchToBundled) return;
    setState({ busy: true, result: null });
    let result: UseBundledBackendResult;
    try { result = await switchToBundled(); } catch { result = { ok: false, code: 'HOST_ERROR', message: 'the backend could not be changed', backup: null }; }
    setState({ busy: false, result });
  };
  return (
    <>
      <KeyValue items={[['Backend source', source], ['Bundled backend', <span key="bb" className="small" data-testid="bundled-backend">{bundledText}</span>]]} />
      {provenance.problem && <p className="small" role="alert" data-testid="backend-problem">{provenance.problem}</p>}
      {provenance.source === 'override' && switchToBundled && (
        <p className="small">
          <button type="button" data-testid="use-bundled-backend" disabled={!b?.available || state.busy || state.result?.ok === true} onClick={() => void run()}>Use the Bundled Backend</button>
          {' '}<span className="muted">{b?.available ? 'Kriya asks you to confirm, backs up its settings and restarts.' : 'Available once the bundled backend verifies.'}</span>
        </p>
      )}
      {state.result && <p className="small" role="status" data-testid="use-bundled-result">{state.result.ok ? `${state.result.message}. Restarting Kriya…` : `Not changed${state.result.code ? ` (${state.result.code})` : ''}: ${state.result.message}`}</p>}
    </>
  );
}

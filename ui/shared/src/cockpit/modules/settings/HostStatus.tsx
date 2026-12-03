import { Badge, KeyValue, ModelServerLine, Panel, QualificationTable, hasData, toAvailability, useAsync, useCapabilities, useCapabilitiesState, useProvider, whyNot } from '../../core';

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
      {models}
      <p className="muted small">Skills depend on a project&apos;s configuration: open or create a project to see the Skills it would use (Project → Skills).</p>
    </Panel>
  );
}

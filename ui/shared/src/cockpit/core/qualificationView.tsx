import { Badge } from '../design';
import type { ProjectRecommendation } from '../../model/kup';

/** DESKTOP-ONBOARDING-001: how a project.recommendation answer is shown (Settings' "This computer" and the Configure Project card). Kriya's words only. */
/** One row per distinct model: the worst status any of its role bindings has (QUALIFIED only when every binding is). */
export function modelStatuses(rec: ProjectRecommendation): Array<{ model: string; status: string; roles: string[] }> {
  const rows = new Map<string, { model: string; status: string; roles: string[] }>();
  for (const b of rec.bindings) {
    const model = b.model ?? 'unknown';
    const row = rows.get(model) ?? { model, status: 'QUALIFIED', roles: [] };
    if (b.status !== 'QUALIFIED') row.status = b.status ?? 'UNKNOWN';
    if (!row.roles.includes(b.role)) row.roles.push(b.role);
    rows.set(model, row);
  }
  return [...rows.values()];
}

export function QualificationTable({ rec }: { rec: ProjectRecommendation }) {
  return (
    <table className="ck-table" aria-label="Model qualification">
      <thead><tr><th>Model</th><th>On this computer</th><th>Used by</th></tr></thead>
      <tbody>
        {modelStatuses(rec).map((r) => (
          <tr key={r.model}>
            <td className="mono small">{r.model}</td>
            <td>{r.status === 'QUALIFIED' ? <Badge tone="ok">qualified</Badge> : <Badge tone="warn">{r.status.toLowerCase().replace(/_/g, ' ')}</Badge>}</td>
            <td className="small">{r.roles.join(', ')}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export function ModelServerLine({ rec }: { rec: ProjectRecommendation }) {
  const failed = rec.model_server.probes.find((p) => !p.answered);
  return rec.model_server.answered
    ? <span><Badge tone="ok">answering</Badge> <span className="mono small">{rec.model_server.base_url}</span></span>
    : <span><Badge tone="warn">not answering</Badge> <span className="mono small">{rec.model_server.base_url}</span>{failed?.problem ? <span className="muted small"> ({failed.problem})</span> : null} <span className="muted small">Start Ollama, then check again.</span></span>;
}


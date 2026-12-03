import { useWorkspace } from '../core';

/** The folder's last path segment, for display only (presentation of a string; the folder's meaning is Kriya's). */
export const folderName = (path: string): string => path.replace(/\/+$/, '').split('/').pop() || path;

/** Names for a list of folders: the last segment, plus the parent folder's name only where two entries would otherwise read the same. */
export function folderLabels(paths: readonly string[]): Map<string, string> {
  const count = new Map<string, number>();
  for (const p of paths) count.set(folderName(p), (count.get(folderName(p)) ?? 0) + 1);
  return new Map(paths.map((p) => {
    const parent = folderName(p.replace(/\/+$/, '').split('/').slice(0, -1).join('/') || '/');
    return [p, (count.get(folderName(p)) ?? 0) > 1 ? `${folderName(p)} — ${parent}` : folderName(p)];
  }));
}

const MAC = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform);
export const OPEN_FOLDER_SHORTCUT = MAC ? '⌘O' : 'Ctrl+O';
export const NEW_PROJECT_SHORTCUT = MAC ? '⌘N' : 'Ctrl+N';
export const SETTINGS_SHORTCUT = MAC ? '⌘,' : 'Ctrl+,';

/** What the person sees before any folder is open: the product name, New Project, Open Folder, Settings, and the folders they opened before. No runs, no fixtures, no assumptions. */
export function WelcomeScreen({ onOpenSettings }: { onOpenSettings?: () => void } = {}) {
  const ws = useWorkspace();
  const stale = ws.notice ? ws.recent.includes(ws.notice.path) : false;
  return (
    <main className="ck-welcome" aria-label="Welcome">
      <h1>Kriya</h1>
      <p className="ck-tagline">Give Kriya an engineering goal. Watch it plan, execute, validate, recover, and prove what happened.</p>
      {ws.canChoose ? (
        <p className="ck-welcome-actions">
          {ws.canCreate ? <><button type="button" className="ck-primary" disabled={ws.busy} onClick={() => void ws.beginProject()}>New Project…</button>{' '}<span className="muted small">{NEW_PROJECT_SHORTCUT}</span>{' '}</> : null}
          <button type="button" className="ck-primary" disabled={ws.busy} onClick={() => void ws.openFolder()}>Open Folder…</button>{' '}
          <span className="muted small">{OPEN_FOLDER_SHORTCUT}</span>
        </p>
      ) : <p className="ck-state" role="status">This host cannot choose a folder.</p>}
      {onOpenSettings ? (
        <p className="ck-welcome-actions">
          <button type="button" onClick={onOpenSettings}>Settings…</button>{' '}<span className="muted small">{SETTINGS_SHORTCUT}</span>
          <span className="muted small"> The backend Kriya uses, the model server and the qualified models; no project needed.</span>
        </p>
      ) : null}
      {ws.busy ? <p className="muted" role="status">Asking Kriya about the folder…</p> : null}
      {ws.notice ? (
        <div className="ck-state" role="alert">
          <strong>Could not open {folderName(ws.notice.path)}</strong>
          {ws.notice.message} <span className="muted small">({ws.notice.code})</span>
          {ws.notice.detail ? <details><summary className="muted small">Technical detail</summary><span className="mono">{ws.notice.detail}</span></details> : null}
          <div>
            {stale ? <button type="button" onClick={() => void ws.forgetRecent(ws.notice!.path)}>Remove from recent</button> : null}{' '}
            <button type="button" onClick={ws.dismissNotice}>Dismiss</button>
          </div>
        </div>
      ) : null}
      {ws.recent.length ? (
        <section aria-label="Recent workspaces">
          <h2>Recent workspaces</h2>
          <ul className="ck-recent">
            {ws.recent.map((path) => (
              <li key={path}>
                <button type="button" disabled={ws.busy} onClick={() => void ws.openRecent(path)} aria-label={`Open ${folderName(path)}`}>
                  <span>{folderName(path)}</span>
                  <span className="muted small mono">{path}</span>
                </button>
                <button type="button" className="ck-quiet" aria-label={`Remove ${folderName(path)} from recent`} onClick={() => void ws.forgetRecent(path)}>Remove</button>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </main>
  );
}

/** A refused open while a workspace is already open: the open workspace is untouched, and the reason is Kriya's. (On the welcome screen the same notice is part of the page.) */
export function WorkspaceNotice() {
  const ws = useWorkspace();
  if (!ws.notice || !ws.current) return null;
  const stale = ws.recent.includes(ws.notice.path);
  return (
    <div className="ck-state ck-notice" role="alert">
      <strong>Could not open {folderName(ws.notice.path)}; {ws.current.facts.name} is still open</strong>
      {ws.notice.message} <span className="muted small">({ws.notice.code})</span>{' '}
      {ws.notice.detail ? <details><summary className="muted small">Technical detail</summary><span className="mono">{ws.notice.detail}</span></details> : null}
      {stale ? <button type="button" onClick={() => void ws.forgetRecent(ws.notice!.path)}>Remove from recent</button> : null}{' '}
      <button type="button" onClick={ws.dismissNotice}>Dismiss</button>
    </div>
  );
}

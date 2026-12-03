/**
 * GUI-F-A1: ONE decision of how the host answers KUP queries, consulted by both IPC handlers (hostInfo and query), so
 * the trust strip can never claim a host state the query handler does not use. Pure: no Electron, no filesystem of
 * its own (the caller injects `exists`).
 *
 *   fixture  D-9 holds: KRIYA_UI_ALLOW_REAL_KRIYA is not '1', or no kriya executable is configured
 *   real     the gate is lifted AND the configured executable exists
 *   packaged a shipped app has NO fixture stand-in (the fake Kriya is not in the bundle, GUI-APP-REAL-DEFAULT-001): it is always real, or an error
 *            that says what is wrong. It never depends on an environment variable a double-click launch cannot carry. Which executable (owner GO
 *            2026-12-03, self-contained application): an operator override (the host-owned kriyaExecutable setting) ALWAYS wins, exactly as before;
 *            with none, the backend bundled in the application - only when bundled_backend.ts verified it - else an error naming why.
 *   error    the gate is lifted and an executable is configured, but it does not exist: every KUP call is a typed
 *            HOST_ERROR until the setting is fixed (the same contract as an invalid configuration directory, F-5) -
 *            never a silent fall-back to the fixture stand-in behind a "real host" trust strip.
 */
export type HostMode =
  | { mode: 'fixture' }
  | { mode: 'real'; executable: string }
  | { mode: 'error'; message: string };

/** The verdict on the application's own bundled backend (bundled_backend.ts), or null while it is not known (not yet verified, or not a packaged app). */
export type BundledVerdict = { ok: true; executable: string } | { ok: false; message: string } | null;

export function resolveHostMode(allowReal: boolean, configured: string | null | undefined, exists: (path: string) => boolean, packaged = false, bundled: BundledVerdict = null): HostMode {
  if (packaged && !configured) {
    if (bundled?.ok) return { mode: 'real', executable: bundled.executable };
    return { mode: 'error', message: bundled ? `the Kriya backend bundled with this application cannot be used: ${bundled.message}` : 'the Kriya backend bundled with this application has not been verified yet; try again in a moment' };
  }
  if (!packaged && (!allowReal || !configured)) return { mode: 'fixture' };
  if (!configured || !exists(configured)) return { mode: 'error', message: `the configured kriya executable does not exist: ${configured}` };
  return { mode: 'real', executable: configured };
}

/** What HostInfo.fixtureMode reports for a mode: true only while the stand-in actually answers. */
export function isFixtureMode(mode: HostMode): boolean {
  return mode.mode === 'fixture';
}

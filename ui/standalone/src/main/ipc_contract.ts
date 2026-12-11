/**
 * The typed allowlist of messages between the renderer and the native layer (gate A-1, A-2 P-R2).
 * Pure module (no Electron import) so the hardening test and the preload share one source of truth.
 * The JSON Schema for this contract lands in ui/kup in Phase B; this is its TypeScript face.
 */
export const IPC_CHANNELS = {
  query: 'kriya:kup:query',
  openInIde: 'kriya:host:openInIde',
  clipboardWrite: 'kriya:host:clipboard:write',
  settingGet: 'kriya:host:setting:get',
  settingSet: 'kriya:host:setting:set',
  hostInfo: 'kriya:host:info',
  // M5 workspace lifecycle. The renderer never names a folder to open: the NATIVE chooser (main) returns a path, and only a path the
  // person chose (or one remembered from an earlier choice) can be handed to Kriya as a workspace argument.
  chooseWorkspace: 'kriya:host:workspace:choose',
  recentWorkspaces: 'kriya:host:workspace:recent',
  rememberWorkspace: 'kriya:host:workspace:remember',
  forgetWorkspace: 'kriya:host:workspace:forget',
  // M6 execution. Start Run is the ONLY execution action: a typed request (workspace + goal), no command text, no options. The host launches the
  // one allowlisted Kriya command line itself (execution_host.ts); executionState reports the process, never the run's outcome.
  startRun: 'kriya:host:execution:start',
  executionState: 'kriya:host:execution:state',
  // GUI final: the review decision. ONE typed action (workspace + the identities Kriya gave the pending review + approve|reject); the host forwards it to
  // Kriya's review-decision action and reports Kriya's answer. The renderer cannot name a command, an option or a different authority.
  decideApproval: 'kriya:host:execution:decide',
  // Demo V2: the runtime-command decision, a DIFFERENT subject from the change review above (allowing Kriya to run exact verification commands, not applying a change). ONE typed action
  // ({workspace, launch_id, review_id, command_fingerprint, decision}); an approve is re-proved by the host and confirmed by a native dialog in the main process. See runtime_command_host.ts.
  decideRuntimeCommand: 'kriya:host:execution:decide-runtime',
  // Verifier-defect repair authorization (owner rulings 2026-11-13): a THIRD subject - the person's semantic decision that one exact verifier conflicts with the canonical contract.
  // ONE typed action ({workspace, launch_id, review_id, authorization_fingerprint, decision}); an approve is re-proved by the host against Kriya's own launch record and confirmed by a
  // native dialog in the main process. See verifier_repair_host.ts.
  decideVerifierRepair: 'kriya:host:execution:decide-verifier-repair',
  // The verifier SEMANTIC review decision (VERIFIER-SEMANTIC-REVIEW-001): one of three words of its own. See verifier_semantic_host.ts.
  decideVerifierSemantic: 'kriya:host:execution:decide-verifier-semantic',
  // PLAN-REVIEW-001: the person's decision on Kriya's validated plan (approve / request_changes with corrections / cancel). See plan_review_host.ts.
  decidePlanReview: 'kriya:host:execution:decide-plan-review',
  // GUI configuration approval: ONE typed action ({workspace, fingerprint}) that asks Kriya to record the approval for the configuration the person reviewed.
  // Deliberately NOT part of the generic query channel (`configuration.approve` is refused there, like `workspace.create`); the renderer can never name a setting,
  // a value, a path or a digest to trust. See config_approval_host.ts.
  approveConfiguration: 'kriya:host:config:approve',
  // Project Setup: ONE typed action ({workspace}) that asks Kriya to create its recommended kriya.yaml in the open folder. A mutation, so (like workspace.create and
  // configuration.approve) it is refused on the generic query channel. The request carries no setting, model, path or content. See project_setup_host.ts.
  initializeProject: 'kriya:host:project:initialize',
  // Self-contained application (owner GO 2026-12-03): "Use the bundled backend". NO argument: it can only CLEAR the host-owned operator override
  // (kriyaExecutable), after a native confirmation and a byte-verified backup of the settings file. See backend_reset_host.ts.
  useBundledBackend: 'kriya:host:backend:use-bundled',
  // End-user experience: New Project. Two typed steps; the renderer never names where a project is created (an opaque token for a folder the person chose
  // in the NATIVE chooser stands for the parent) and Kriya (`workspace.create`) makes the folder. See project_host.ts.
  chooseProjectParent: 'kriya:host:project:choose-parent',
  createProject: 'kriya:host:project:create',
  // A native notification for one of three durable moments (approval waiting, run finished, run ended without success). A closed kind + the launch id; the host builds the text.
  notifyRun: 'kriya:host:execution:notify',
  // Open the open workspace's folder itself in Finder. No argument: the host opens the folder IT has open (the renderer names no path).
  revealWorkspace: 'kriya:host:workspace:reveal',
  // Open a terminal in the open workspace's folder (macOS). No argument: the host opens it at the folder IT has open (canonical); nothing is executed in the terminal.
  openTerminal: 'kriya:host:workspace:open-terminal',
  // Cancel Run: no argument - the host stops the run IT started (the terminal's own Ctrl-C, then a kill after a grace period) and reports only whether a process was stopped.
  // Whether the folder is clean afterwards is Kriya's answer (`runs status`), read by the cockpit. See execution_host.ts cancel().
  cancelRun: 'kriya:host:execution:cancel',
  // Recover Project: no argument - Kriya's `runs recover` on the folder THIS host has open, after a native confirmation. See recover_host.ts.
  recoverWorkspace: 'kriya:host:workspace:recover',
  // DESKTOP-CONFIG-001: save the open folder's kriya.yaml THROUGH KRIYA (`configuration.update`: digest compare-and-swap, validated as a run resolves it, atomic, history
  // outside the folder). A mutation, so it is refused on the generic query channel; the host checks the folder is the open one and no run of this host is active.
  updateConfiguration: 'kriya:host:config:update',
  // DESKTOP-CONFIG-001: Qualify - run Kriya's own `kriya model qualify --model <model>` in the open folder after a NATIVE confirmation (it sends the qualification
  // cases to the local model). One at a time; never while a run of this host is active. The state channel reports the process and its output lines, never a verdict
  // of its own: the qualification status is Kriya's (models.list / execution.preflight). See qualify_host.ts.
  startQualification: 'kriya:host:model:qualify',
  qualificationState: 'kriya:host:model:qualify-state',
  cancelQualification: 'kriya:host:model:qualify-cancel',
  // DESKTOP-CONFIG-001: open the open folder's project Skills folder (<folder>/skills, the source `skills.load_cwd` reads) in Finder. No argument.
  openSkillsFolder: 'kriya:host:workspace:open-skills',
} as const;
/** Main -> renderer notifications (one-way; the preload exposes a subscription, never a send). */
export const MENU_CHANNEL = 'kriya:host:menu';
export const MENU_COMMANDS = ['openFolder', 'newProject', 'showRun', 'openSettings'] as const;
export type MenuCommand = (typeof MENU_COMMANDS)[number];
export const RECENT_WORKSPACES_MAX = 10;
export type IpcChannel = (typeof IPC_CHANNELS)[keyof typeof IPC_CHANNELS];
export const ALLOWED_CHANNELS: readonly IpcChannel[] = Object.values(IPC_CHANNELS);

export const EDITOR_IDS = ['vscode', 'intellij', 'eclipse'] as const;
export type EditorId = (typeof EDITOR_IDS)[number];
export const SETTING_KEYS = ['editor', 'kriyaExecutable', 'workspacePath', 'configDirectory'] as const;
export type SettingKey = (typeof SETTING_KEYS)[number];

export const LIMITS = {
  listMax: 200,
  evidencePageMax: 1000,
  evidenceFilterMax: 256,
  listDefault: 50,
  runIdMax: 256,
  catalogIdMax: 200, // kriya/kup/catalog_ops.py::ID_MAX
  cursorMax: 1024,
  pathMax: 4096,
  clipboardMax: 8 * 1024 * 1024,
  goalMax: 16000, // kriya/control/launch.py::GOAL_MAX_CHARS
} as const;
export const LAUNCH_ID_RE = /^\d{8}T\d{6}-[0-9a-f]{8}$/;
export const REVIEW_ID_RE = /^ra-[0-9a-f]{24}$/;
export const CANDIDATE_DIGEST_RE = /^sha256:[0-9a-f]{64}$/;

const RUN_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]*$/;
// A cursor must start alphanumeric so it can never be read as an option by the kriya CLI (`--cursor --help`).
const CURSOR_RE = /^[A-Za-z0-9][A-Za-z0-9+/=_-]*$/;

export type ValidationResult<T> = { ok: true; value: T } | { ok: false; message: string };

const SNAPSHOT_ID_RE = /^\d{8}T\d{12}Z-[0-9a-f]{8}$/;

export type KupRequest =
  | { operation: 'capabilities' }
  | { operation: 'snapshot.acquire'; workspace?: string }
  | { operation: 'snapshot.list'; verify?: boolean }
  | { operation: 'snapshot.prune'; keep?: number }
  | { operation: 'snapshot.verify'; snapshot_id: string }
  | { operation: 'history.list'; snapshot_id: string; limit?: number; cursor?: string; workspace?: string }
  | { operation: 'history.detail'; snapshot_id: string; run_id: string }
  | { operation: 'history.prompt'; snapshot_id: string; run_id: string }
  | { operation: 'workspace.status'; workspace: string }
  | { operation: 'workspace.describe'; workspace: string }
  | { operation: 'execution.preflight'; workspace: string }
  | { operation: 'launch.status'; workspace: string; launch_id: string }
  | { operation: 'run.log'; run_id: string; cursor?: string; limit?: number }
  | { operation: 'workspace.create'; parent: string; name: string }
  | { operation: 'configuration.approval_status'; workspace: string }
  | { operation: 'configuration.approve'; workspace: string; fingerprint: string }
  | { operation: 'configuration.document'; workspace: string }
  | { operation: 'configuration.update'; workspace: string; base_digest: string; changes_json?: string; document?: string; validate_only?: boolean }
  | { operation: 'models.list'; workspace: string }
  | { operation: 'project.recommendation'; workspace?: string }
  | { operation: 'project.initialize'; workspace: string }
  | { operation: 'change_approval.review'; workspace: string; launch_id: string; review_id: string }
  | { operation: 'runtime_command.review'; workspace: string; launch_id: string; review_id: string }
  | { operation: 'clarification.status'; workspace: string; run_id: string }
  | { operation: 'clarification.pending'; workspace: string }
  | { operation: 'clarification.answer'; workspace: string; run_id: string; answers_json: string }
  | { operation: 'execution.context'; workspace: string }
  | { operation: 'execution.model_probe'; workspace: string }
  | { operation: 'skills.list'; workspace: string }
  | { operation: 'skills.describe'; workspace: string; skill_id: string }
  | { operation: 'tools.list'; workspace: string }
  | { operation: 'tools.describe'; workspace: string; tool_id: string }
  | { operation: 'tools.approval_state'; workspace: string; tool_id: string }
  | { operation: 'mr.list' }
  | { operation: 'mr.status'; mr_id: string }
  | { operation: 'evidence.manifest'; run_id: string; snapshot_id?: string; from_trace?: boolean }
  | { operation: 'evidence.verify'; run_id: string }
  | { operation: 'evidence.change_content'; run_id: string; seq: number; part: string }
  | { operation: 'evidence.call_content'; run_id: string; seq: number; part: string }
  | { operation: 'evidence.records'; run_id: string; unit?: string; phase?: string; role?: string; attempt?: number; from_seq?: number; kind?: string[]; limit?: number; cursor?: string };

export function validateSnapshotId(v: unknown): ValidationResult<string> {
  if (typeof v !== 'string' || !SNAPSHOT_ID_RE.test(v)) return { ok: false, message: 'snapshot_id must be a published snapshot id (YYYYMMDDTHHMMSSffffffZ-xxxxxxxx)' };
  return { ok: true, value: v };
}

function isObj(v: unknown): v is Record<string, unknown> { return typeof v === 'object' && v !== null && !Array.isArray(v); }

/** A catalog item id (a skill name, or mcp:<server> / plugin:<name>): bounded, no control characters. An id is identity, never a path the host opens. */
export function validateCatalogId(v: unknown, key: string): ValidationResult<string> {
  // eslint-disable-next-line no-control-regex -- control characters are exactly what is refused
  if (typeof v !== 'string' || !v.length || v.length > LIMITS.catalogIdMax || /[\u0000-\u001f\u007f]/.test(v)) return { ok: false, message: `${key} must be a non-empty string of at most ${LIMITS.catalogIdMax} characters without control characters` };
  return { ok: true, value: v };
}

export function validateRunId(v: unknown): ValidationResult<string> {
  if (typeof v !== 'string' || !v.length || v.length > LIMITS.runIdMax) return { ok: false, message: 'run_id must be a non-empty string of at most 256 chars' };
  if (!RUN_ID_RE.test(v)) return { ok: false, message: 'run_id contains characters outside [A-Za-z0-9._:-]' };
  return { ok: true, value: v };
}

export function validateCursor(v: unknown): ValidationResult<string> {
  if (typeof v !== 'string' || !v.length || v.length > LIMITS.cursorMax) return { ok: false, message: 'cursor must be a non-empty string of at most 1024 chars' };
  if (!CURSOR_RE.test(v)) return { ok: false, message: 'cursor contains characters outside the opaque-token alphabet' };
  return { ok: true, value: v };
}

export function validateWorkspacePath(v: unknown): ValidationResult<string> {
  if (typeof v !== 'string' || !v.length || v.length > LIMITS.pathMax) return { ok: false, message: 'workspace must be a non-empty path' };
  // eslint-disable-next-line no-control-regex -- control characters are exactly what is refused
  if (!v.startsWith('/') || /[\u0000-\u001f]/.test(v)) return { ok: false, message: 'workspace must be an absolute path without control characters' };
  return { ok: true, value: v };
}

/** Validate an untrusted renderer message into a typed KUP request. Unknown operations and extra keys are refused. */
export function validateKupRequest(v: unknown): ValidationResult<KupRequest> {
  if (!isObj(v) || typeof v.operation !== 'string') return { ok: false, message: 'request must be an object with an operation' };
  const keys = Object.keys(v).sort();
  switch (v.operation) {
    case 'capabilities':
      return keys.join() === 'operation' ? { ok: true, value: { operation: 'capabilities' } } : { ok: false, message: 'capabilities takes no parameters' };
    case 'snapshot.acquire': {
      if (!keys.every((k) => ['operation', 'workspace'].includes(k))) return { ok: false, message: 'snapshot.acquire accepts only workspace' };
      if ('workspace' in v && v.workspace !== undefined) { const w = validateWorkspacePath(v.workspace); if (!w.ok) return w; return { ok: true, value: { operation: 'snapshot.acquire', workspace: w.value } }; }
      return { ok: true, value: { operation: 'snapshot.acquire' } };
    }
    case 'snapshot.list': {
      if (!keys.every((k) => ['operation', 'verify'].includes(k))) return { ok: false, message: 'snapshot.list accepts only verify' };
      if ('verify' in v && typeof v.verify !== 'boolean') return { ok: false, message: 'verify must be a boolean' };
      return { ok: true, value: 'verify' in v ? { operation: 'snapshot.list', verify: v.verify as boolean } : { operation: 'snapshot.list' } };
    }
    case 'snapshot.prune': {
      if (!keys.every((k) => ['operation', 'keep'].includes(k))) return { ok: false, message: 'snapshot.prune accepts only keep' };
      if ('keep' in v && (typeof v.keep !== 'number' || !Number.isInteger(v.keep) || v.keep < 0 || v.keep > 1000)) return { ok: false, message: 'keep must be an integer in 0..1000' };
      return { ok: true, value: 'keep' in v ? { operation: 'snapshot.prune', keep: v.keep as number } : { operation: 'snapshot.prune' } };
    }
    case 'snapshot.verify': {
      if (keys.join() !== 'operation,snapshot_id') return { ok: false, message: 'snapshot.verify takes exactly snapshot_id' };
      const sid = validateSnapshotId(v.snapshot_id); if (!sid.ok) return sid;
      return { ok: true, value: { operation: 'snapshot.verify', snapshot_id: sid.value } };
    }
    case 'history.list': {
      if (!keys.every((k) => ['operation', 'snapshot_id', 'limit', 'cursor', 'workspace'].includes(k))) return { ok: false, message: 'history.list accepts only snapshot_id, limit, cursor and workspace' };
      const sid = validateSnapshotId(v.snapshot_id); if (!sid.ok) return sid;
      const out: KupRequest = { operation: 'history.list', snapshot_id: sid.value };
      if ('limit' in v) {
        if (typeof v.limit !== 'number' || !Number.isInteger(v.limit) || v.limit < 1 || v.limit > LIMITS.listMax) return { ok: false, message: `limit must be an integer in 1..${LIMITS.listMax}` };
        out.limit = v.limit;
      }
      if ('cursor' in v) { const c = validateCursor(v.cursor); if (!c.ok) return c; out.cursor = c.value; }
      if ('workspace' in v) { const w = validateWorkspacePath(v.workspace); if (!w.ok) return w; out.workspace = w.value; }
      return { ok: true, value: out };
    }
    case 'history.detail':
    case 'history.prompt': {
      if (keys.join() !== 'operation,run_id,snapshot_id') return { ok: false, message: `${v.operation} takes exactly snapshot_id and run_id` };
      const sid = validateSnapshotId(v.snapshot_id); if (!sid.ok) return sid;
      const r = validateRunId(v.run_id); if (!r.ok) return r;
      return { ok: true, value: { operation: v.operation, snapshot_id: sid.value, run_id: r.value } };
    }
    case 'evidence.manifest': {
      if (!keys.every((k) => ['operation', 'run_id', 'snapshot_id', 'from_trace'].includes(k))) return { ok: false, message: 'evidence.manifest accepts only run_id, snapshot_id and from_trace' };
      const r = validateRunId(v.run_id); if (!r.ok) return r;
      const out: KupRequest = { operation: 'evidence.manifest', run_id: r.value };
      if ('snapshot_id' in v) { const sid = validateSnapshotId(v.snapshot_id); if (!sid.ok) return sid; out.snapshot_id = sid.value; }
      if ('from_trace' in v) { if (typeof v.from_trace !== 'boolean') return { ok: false, message: 'from_trace must be a boolean' }; out.from_trace = v.from_trace; }
      return { ok: true, value: out };
    }
    case 'evidence.verify': {
      if (keys.join() !== 'operation,run_id') return { ok: false, message: 'evidence.verify takes exactly run_id' };
      const r = validateRunId(v.run_id); if (!r.ok) return r;
      return { ok: true, value: { operation: 'evidence.verify', run_id: r.value } };
    }
    case 'evidence.change_content':
    case 'evidence.call_content': {
      if (keys.join() !== 'operation,part,run_id,seq') return { ok: false, message: `${v.operation} takes exactly run_id, seq and part` };
      const r = validateRunId(v.run_id); if (!r.ok) return r;
      if (!boundedInt(v.seq, 1, 1_000_000_000)) return { ok: false, message: 'seq must be an integer >= 1' };
      if (typeof v.part !== 'string' || !/^[a-z_]{1,32}$/.test(v.part)) return { ok: false, message: 'part must be a lowercase key name' };
      return { ok: true, value: { operation: v.operation, run_id: r.value, seq: v.seq, part: v.part } };
    }
    case 'evidence.records': return validateEvidenceRecords(v, keys);
    case 'workspace.create':
      // Never reachable from the renderer's generic query channel: creating a folder needs the token-gated, native-chooser flow (project_host.ts).
      return { ok: false, message: 'workspace.create is not available through the query channel' };
    case 'configuration.approve':
      // Never reachable from the renderer's generic query channel: an approval is a security decision with its own typed channel (config_approval_host.ts).
      return { ok: false, message: 'configuration.approve is not available through the query channel' };
    case 'project.initialize':
      // Never reachable from the renderer's generic query channel: creating a configuration file is a mutation with its own typed channel (project_setup_host.ts).
      return { ok: false, message: 'project.initialize is not available through the query channel' };
    case 'configuration.update':
      // DESKTOP-CONFIG-001: never reachable from the generic query channel: writing the configuration is a mutation with its own typed channel (config_edit_host.ts).
      return { ok: false, message: 'configuration.update is not available through the query channel' };
    case 'project.recommendation': {
      // DESKTOP-ONBOARDING-001: read-only (what Project Setup would write and whether its models are qualified here). The folder is optional:
      // without one it is the host-level answer the welcome screen's Settings shows; with one it passes the same chosen-folder gate as every read.
      if (!keys.every((k) => ['operation', 'workspace'].includes(k))) return { ok: false, message: 'project.recommendation accepts only workspace' };
      if ('workspace' in v && v.workspace !== undefined) { const w = validateWorkspacePath(v.workspace); if (!w.ok) return w; return { ok: true, value: { operation: 'project.recommendation', workspace: w.value } }; }
      return { ok: true, value: { operation: 'project.recommendation' } };
    }
    case 'configuration.approval_status':
    case 'configuration.document':
    case 'models.list':
    case 'workspace.status':
    case 'workspace.describe':
    case 'execution.context':
    case 'execution.model_probe':
    case 'skills.list':
    case 'tools.list':
    case 'execution.preflight': {
      if (keys.join() !== 'operation,workspace') return { ok: false, message: `${v.operation} takes exactly workspace` };
      const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
      return { ok: true, value: { operation: v.operation, workspace: w.value } };
    }
    case 'skills.describe':
    case 'tools.describe':
    case 'tools.approval_state': {
      const idKey = v.operation === 'skills.describe' ? 'skill_id' : 'tool_id';
      if (keys.join() !== ['operation', idKey, 'workspace'].sort().join()) return { ok: false, message: `${v.operation} takes exactly workspace and ${idKey}` };
      const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
      const id = validateCatalogId(v[idKey], idKey); if (!id.ok) return id;
      return { ok: true, value: (v.operation === 'skills.describe' ? { operation: v.operation, workspace: w.value, skill_id: id.value } : { operation: v.operation, workspace: w.value, tool_id: id.value }) as KupRequest };
    }
    case 'clarification.pending': {
      // GOAL-CLARIFICATION-001: a READ of the open folder's stopped runs still waiting on the person.
      if (keys.join() !== 'operation,workspace') return { ok: false, message: 'clarification.pending takes exactly workspace' };
      const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
      return { ok: true, value: { operation: 'clarification.pending', workspace: w.value } };
    }
    case 'clarification.status':
    case 'clarification.answer': {
      // GOAL-CLARIFICATION-001: the READ of a stopped run's validated questions, or the person's answers written ONCE (Kriya validates every answer against the
      // persisted questions; an answer is never a security approval). The run id is the launch id Kriya gave the stopped run.
      const want = v.operation === 'clarification.answer' ? 'answers_json,operation,run_id,workspace' : 'operation,run_id,workspace';
      if (keys.join() !== want) return { ok: false, message: `${v.operation} takes exactly ${v.operation === 'clarification.answer' ? 'workspace, run_id and answers_json' : 'workspace and run_id'}` };
      const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
      if (typeof v.run_id !== 'string' || !LAUNCH_ID_RE.test(v.run_id)) return { ok: false, message: 'run_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
      if (v.operation === 'clarification.status') return { ok: true, value: { operation: 'clarification.status', workspace: w.value, run_id: v.run_id } };
      if (typeof v.answers_json !== 'string' || v.answers_json.length < 2 || v.answers_json.length > CLARIFICATION_ANSWERS_MAX || v.answers_json.includes('\0')) return { ok: false, message: `answers_json must be a JSON text of at most ${CLARIFICATION_ANSWERS_MAX} characters` };
      return { ok: true, value: { operation: 'clarification.answer', workspace: w.value, run_id: v.run_id, answers_json: v.answers_json } };
    }
    case 'mr.list':
      // A READ of the recorded multi-repository changes (the coordinator's durable records); no folder, no configuration, nothing started.
      if (keys.join() !== 'operation') return { ok: false, message: 'mr.list takes no arguments' };
      return { ok: true, value: { operation: 'mr.list' } };
    case 'mr.status': {
      // A READ of one recorded multi-repository change by the identity Kriya gave it (64 lowercase hex); it approves and applies nothing.
      if (keys.join() !== 'mr_id,operation') return { ok: false, message: 'mr.status takes exactly mr_id' };
      if (typeof v.mr_id !== 'string' || !/^[0-9a-f]{64}$/.test(v.mr_id)) return { ok: false, message: 'mr_id must be 64 lowercase hexadecimal characters' };
      return { ok: true, value: { operation: 'mr.status', mr_id: v.mr_id } };
    }
    case 'change_approval.review': {
      // A READ of the exact proposed change of one review Kriya gave for the open folder (Kriya re-proves it against the review's digests); it approves nothing.
      if (keys.join() !== 'launch_id,operation,review_id,workspace') return { ok: false, message: 'change_approval.review takes exactly workspace, launch_id and review_id' };
      const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
      if (typeof v.launch_id !== 'string' || !LAUNCH_ID_RE.test(v.launch_id)) return { ok: false, message: 'launch_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
      if (typeof v.review_id !== 'string' || !/^ra-[0-9a-f]{24}$/.test(v.review_id)) return { ok: false, message: 'review_id must be a review identity Kriya gave (ra-<24 hex>)' };
      return { ok: true, value: { operation: 'change_approval.review', workspace: w.value, launch_id: v.launch_id, review_id: v.review_id } };
    }
    case 'runtime_command.review': {
      // A READ of the exact proposed change of one review Kriya gave for the open folder (Kriya re-proves it against the review's digests); it approves nothing.
      if (keys.join() !== 'launch_id,operation,review_id,workspace') return { ok: false, message: 'runtime_command.review takes exactly workspace, launch_id and review_id' };
      const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
      if (typeof v.launch_id !== 'string' || !LAUNCH_ID_RE.test(v.launch_id)) return { ok: false, message: 'launch_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
      if (typeof v.review_id !== 'string' || !/^ra-[0-9a-f]{24}$/.test(v.review_id)) return { ok: false, message: 'review_id must be a review identity Kriya gave (ra-<24 hex>)' };
      return { ok: true, value: { operation: 'runtime_command.review', workspace: w.value, launch_id: v.launch_id, review_id: v.review_id } };
    }
    case 'run.log': {
      if (!keys.every((k) => ['operation', 'run_id', 'cursor', 'limit'].includes(k))) return { ok: false, message: 'run.log accepts only run_id, cursor and limit' };
      const r = validateRunId(v.run_id); if (!r.ok) return r;
      const out: Extract<KupRequest, { operation: 'run.log' }> = { operation: 'run.log', run_id: r.value };
      if (v.cursor !== undefined) { if (typeof v.cursor !== 'string' || !/^o[0-9]{1,12}$/.test(v.cursor)) return { ok: false, message: 'cursor must be a value returned by a previous run.log page' }; out.cursor = v.cursor; }
      if (v.limit !== undefined) { if (typeof v.limit !== 'number' || !Number.isInteger(v.limit) || v.limit < 1 || v.limit > 500) return { ok: false, message: 'limit must be an integer from 1 to 500' }; out.limit = v.limit; }
      return { ok: true, value: out };
    }
    case 'launch.status': {
      if (keys.join() !== 'launch_id,operation,workspace') return { ok: false, message: 'launch.status takes exactly workspace and launch_id' };
      const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
      if (typeof v.launch_id !== 'string' || !LAUNCH_ID_RE.test(v.launch_id)) return { ok: false, message: 'launch_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
      return { ok: true, value: { operation: 'launch.status', workspace: w.value, launch_id: v.launch_id } };
    }
    default:
      return { ok: false, message: `unknown operation ${String(v.operation)}` };
  }
}

const EVIDENCE_RECORDS_KEYS = ['operation', 'run_id', 'unit', 'phase', 'role', 'attempt', 'from_seq', 'kind', 'limit', 'cursor'];
const KIND_RE = /^[a-z][a-z_]*(\.[a-z_]+)*$/;

function boundedInt(v: unknown, min: number, max: number): v is number { return typeof v === 'number' && Number.isInteger(v) && v >= min && v <= max; }

function validateEvidenceRecords(v: Record<string, unknown>, keys: string[]): ValidationResult<KupRequest> {
  if (!keys.every((k) => EVIDENCE_RECORDS_KEYS.includes(k))) return { ok: false, message: `evidence.records accepts only ${EVIDENCE_RECORDS_KEYS.slice(1).join(', ')}` };
  const r = validateRunId(v.run_id); if (!r.ok) return r;
  const out: Extract<KupRequest, { operation: 'evidence.records' }> = { operation: 'evidence.records', run_id: r.value };
  for (const name of ['unit', 'phase', 'role'] as const) {
    if (!(name in v)) continue;
    const t = v[name];
    // eslint-disable-next-line no-control-regex -- control characters are exactly what is refused
    if (typeof t !== 'string' || !t.length || t.length > LIMITS.evidenceFilterMax || /[\u0000-\u001f]/.test(t)) return { ok: false, message: `${name} must be a non-empty string without control characters, at most ${LIMITS.evidenceFilterMax} chars` };
    out[name] = t;
  }
  if ('attempt' in v) { if (!boundedInt(v.attempt, 0, 1_000_000)) return { ok: false, message: 'attempt must be an integer in 0..1000000' }; out.attempt = v.attempt; }
  if ('from_seq' in v) { if (!boundedInt(v.from_seq, 1, 1_000_000_000)) return { ok: false, message: 'from_seq must be an integer >= 1' }; out.from_seq = v.from_seq; }
  if ('limit' in v) { if (!boundedInt(v.limit, 1, LIMITS.evidencePageMax)) return { ok: false, message: `limit must be an integer in 1..${LIMITS.evidencePageMax}` }; out.limit = v.limit; }
  if ('kind' in v) {
    const k = v.kind;
    if (!Array.isArray(k) || !k.length || k.length > 40 || !k.every((x) => typeof x === 'string' && x.length <= 64 && KIND_RE.test(x))) return { ok: false, message: 'kind must be a non-empty list of record kind names' };
    out.kind = k as string[];
  }
  if ('cursor' in v) { const c = validateCursor(v.cursor); if (!c.ok) return c; out.cursor = c.value; }
  return { ok: true, value: out };
}

/** The bound of a clarification answer set (kriya/kup/clarification_ops.py refuses more, again). */
export const CLARIFICATION_ANSWERS_MAX = 32768;
/** Exactly one of `goal` (a new run) or `continue_clarification` (GOAL-CLARIFICATION-001: a NEW run continuing a stopped run with the person's submitted answers;
 * the goal and the answers come from Kriya's human-decision store, never from the renderer). */
export type StartRunRequest = { workspace: string; goal: string; continue_clarification?: undefined } | { workspace: string; continue_clarification: string; goal?: undefined };

/** Start Run: exactly {workspace, goal}. Any other key is refused - there are no options to carry (a launch is non-interactive and cannot widen anything). */
export function validateStartRun(v: unknown): ValidationResult<StartRunRequest> {
  if (isObj(v) && Object.keys(v).sort().join() === 'continue_clarification,workspace') {
    const cw = validateWorkspacePath(v.workspace); if (!cw.ok) return cw;
    if (typeof v.continue_clarification !== 'string' || !LAUNCH_ID_RE.test(v.continue_clarification)) return { ok: false, message: 'continue_clarification must be the run id of the stopped run (YYYYMMDDTHHMMSS-xxxxxxxx)' };
    return { ok: true, value: { workspace: cw.value, continue_clarification: v.continue_clarification } };
  }
  if (!isObj(v) || Object.keys(v).sort().join() !== 'goal,workspace') return { ok: false, message: 'startRun takes exactly workspace and goal (or workspace and continue_clarification)' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (typeof v.goal !== 'string' || !v.goal.trim().length) return { ok: false, message: 'an engineering goal is required' };
  if (v.goal.length > LIMITS.goalMax) return { ok: false, message: `the goal is ${v.goal.length} characters; the limit is ${LIMITS.goalMax}` };
  if (v.goal.includes('\0')) return { ok: false, message: 'the goal contains a NUL character' };
  return { ok: true, value: { workspace: w.value, goal: v.goal } };
}

export interface DecideApprovalRequest { workspace: string; launch_id: string; review_id: string; candidate_digest: string; decision: 'approve' | 'reject' }

/** Review decision: exactly these five fields, each in its closed grammar. There is no field for 'always', 'whatever is current', an option or a mode. */
export function validateDecideApproval(v: unknown): ValidationResult<DecideApprovalRequest> {
  if (!isObj(v) || Object.keys(v).sort().join() !== 'candidate_digest,decision,launch_id,review_id,workspace') return { ok: false, message: 'decideApproval takes exactly workspace, launch_id, review_id, candidate_digest and decision' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (typeof v.launch_id !== 'string' || !LAUNCH_ID_RE.test(v.launch_id)) return { ok: false, message: 'launch_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
  if (typeof v.review_id !== 'string' || !REVIEW_ID_RE.test(v.review_id)) return { ok: false, message: 'review_id is malformed' };
  if (typeof v.candidate_digest !== 'string' || !CANDIDATE_DIGEST_RE.test(v.candidate_digest)) return { ok: false, message: 'candidate_digest is malformed' };
  if (v.decision !== 'approve' && v.decision !== 'reject') return { ok: false, message: 'decision must be approve or reject' };
  return { ok: true, value: { workspace: w.value, launch_id: v.launch_id, review_id: v.review_id, candidate_digest: v.candidate_digest, decision: v.decision } };
}

export const COMMAND_FINGERPRINT_RE = /^sha256:[0-9a-f]{64}$/;
export interface DecideRuntimeCommandRequest { workspace: string; launch_id: string; review_id: string; command_fingerprint: string; decision: 'approve' | 'reject' }

/** Runtime-command decision: exactly these five fields, each in its closed grammar. There is NO field for a command, an argument, a directory, an environment value or stdin: the host
 * re-proves the review through Kriya and everything shown or run comes from Kriya's own record, so a renderer cannot approve a command Kriya did not propose. */
export function validateDecideRuntimeCommand(v: unknown): ValidationResult<DecideRuntimeCommandRequest> {
  if (!isObj(v) || Object.keys(v).sort().join() !== 'command_fingerprint,decision,launch_id,review_id,workspace') return { ok: false, message: 'decideRuntimeCommand takes exactly workspace, launch_id, review_id, command_fingerprint and decision' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (typeof v.launch_id !== 'string' || !LAUNCH_ID_RE.test(v.launch_id)) return { ok: false, message: 'launch_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
  if (typeof v.review_id !== 'string' || !REVIEW_ID_RE.test(v.review_id)) return { ok: false, message: 'review_id is malformed' };
  if (typeof v.command_fingerprint !== 'string' || !COMMAND_FINGERPRINT_RE.test(v.command_fingerprint)) return { ok: false, message: 'command_fingerprint is malformed' };
  if (v.decision !== 'approve' && v.decision !== 'reject') return { ok: false, message: 'decision must be approve or reject' };
  return { ok: true, value: { workspace: w.value, launch_id: v.launch_id, review_id: v.review_id, command_fingerprint: v.command_fingerprint, decision: v.decision } };
}

export interface DecideVerifierRepairRequest { workspace: string; launch_id: string; review_id: string; authorization_fingerprint: string; decision: 'approve' | 'reject' }

/** Verifier-repair authorization decision: exactly these five fields, each in its closed grammar. There is NO field for a file, a source text, a contract or an outcome: the host re-proves
 * the pending review through Kriya and everything shown comes from Kriya's own record. The fingerprint is the one Kriya bound the review to (the bindings of the run, the plan, the recovery,
 * the verifier bytes, the contract and the owner states); a decision for any other fingerprint is refused by the waiting run (STALE_REVIEW). */
export function validateDecideVerifierRepair(v: unknown): ValidationResult<DecideVerifierRepairRequest> {
  if (!isObj(v) || Object.keys(v).sort().join() !== 'authorization_fingerprint,decision,launch_id,review_id,workspace') return { ok: false, message: 'decideVerifierRepair takes exactly workspace, launch_id, review_id, authorization_fingerprint and decision' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (typeof v.launch_id !== 'string' || !LAUNCH_ID_RE.test(v.launch_id)) return { ok: false, message: 'launch_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
  if (typeof v.review_id !== 'string' || !REVIEW_ID_RE.test(v.review_id)) return { ok: false, message: 'review_id is malformed' };
  if (typeof v.authorization_fingerprint !== 'string' || !COMMAND_FINGERPRINT_RE.test(v.authorization_fingerprint)) return { ok: false, message: 'authorization_fingerprint is malformed' };
  if (v.decision !== 'approve' && v.decision !== 'reject') return { ok: false, message: 'decision must be approve or reject' };
  return { ok: true, value: { workspace: w.value, launch_id: v.launch_id, review_id: v.review_id, authorization_fingerprint: v.authorization_fingerprint, decision: v.decision } };
}

export const VERIFIER_SEMANTIC_DECISION_WORDS = ['expectation_valid', 'expectation_invalid', 'cannot_decide'] as const;
export interface DecideVerifierSemanticRequest { workspace: string; launch_id: string; review_id: string; semantic_fingerprint: string; decision: (typeof VERIFIER_SEMANTIC_DECISION_WORDS)[number]; rationale?: string }

/** DESKTOP-VERIFIER-RATIONALE-001 (owner GO 2026-12-05, live-6): the canonical bound of an `expectation_invalid` rationale - Kriya's own
 * (kriya/policy/approval.py: VERIFIER_SEMANTIC_RATIONALE_MAX_CHARS, counted in code points like Python's len). */
export const SEMANTIC_RATIONALE_MAX_CHARS = 600;
/** Characters a native dialog cannot show faithfully (C0/C1 controls, DEL, soft hyphen, and every invisible formatting / bidirectional / zero-width / line-separator
 * character). Kriya's validator refuses the controls; the host refuses the invisible ones too, because what the person confirms must be exactly what they see. */
// eslint-disable-next-line no-control-regex -- control characters are exactly what is refused
const RATIONALE_UNSHOWABLE = /[\u0000-\u001f\u007f-\u009f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/u;

/** Why `text` is not a rationale the host may confirm and relay, or null when it is one. Nothing is repaired here: the value must ALREADY be normalized (trimmed by the
 * renderer before it is sent), so the confirmed text, the relayed text and the text Kriya records are the same bytes. Kriya re-checks it with its own validator (and
 * refuses, typed RATIONALE_INVALID, what its redaction owner would change). */
export function semanticRationaleProblem(text: unknown): string | null {
  if (typeof text !== 'string') return 'rationale must be text';
  if (text.length === 0 || text.trim().length === 0) return 'rationale is empty: say what expectation is invalid and why';
  if (text !== text.trim()) return 'rationale must be normalized (no leading or trailing spaces) before it is confirmed';
  if ([...text].length > SEMANTIC_RATIONALE_MAX_CHARS) return `rationale is longer than ${SEMANTIC_RATIONALE_MAX_CHARS} characters`;
  if (RATIONALE_UNSHOWABLE.test(text)) return 'rationale must be one line of visible text (no line break, control or invisible formatting character)';
  return null;
}

/** Verifier semantic review decision (VERIFIER-SEMANTIC-REVIEW-001): exactly these five fields, each in its closed grammar, plus - for `expectation_invalid` only, and required
 * with it - the person's normalized `rationale` (DESKTOP-VERIFIER-RATIONALE-001). The decision is one of the review's OWN three words - `approve` and `reject` are refused here.
 * There is NO field for a file, a source text, a contract, a criterion or an outcome: the host re-proves the pending review through Kriya. */
export function validateDecideVerifierSemantic(v: unknown): ValidationResult<DecideVerifierSemanticRequest> {
  const keys = isObj(v) ? Object.keys(v).sort().join() : '';
  if (!isObj(v) || (keys !== 'decision,launch_id,review_id,semantic_fingerprint,workspace' && keys !== 'decision,launch_id,rationale,review_id,semantic_fingerprint,workspace')) return { ok: false, message: 'decideVerifierSemantic takes exactly workspace, launch_id, review_id, semantic_fingerprint and decision (and rationale with expectation_invalid only)' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (typeof v.launch_id !== 'string' || !LAUNCH_ID_RE.test(v.launch_id)) return { ok: false, message: 'launch_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
  if (typeof v.review_id !== 'string' || !REVIEW_ID_RE.test(v.review_id)) return { ok: false, message: 'review_id is malformed' };
  if (typeof v.semantic_fingerprint !== 'string' || !COMMAND_FINGERPRINT_RE.test(v.semantic_fingerprint)) return { ok: false, message: 'semantic_fingerprint is malformed' };
  const decision = VERIFIER_SEMANTIC_DECISION_WORDS.find((word) => word === v.decision);
  if (decision === undefined) return { ok: false, message: 'decision must be expectation_valid, expectation_invalid or cannot_decide' };
  const base = { workspace: w.value, launch_id: v.launch_id, review_id: v.review_id, semantic_fingerprint: v.semantic_fingerprint, decision };
  if (decision !== 'expectation_invalid') {
    if ('rationale' in v) return { ok: false, message: `${decision} carries no rationale` };
    return { ok: true, value: base };
  }
  if (!('rationale' in v)) return { ok: false, message: 'expectation_invalid requires a rationale: what expectation is invalid and why' };
  const problem = semanticRationaleProblem(v.rationale);
  if (problem !== null) return { ok: false, message: problem };
  return { ok: true, value: { ...base, rationale: v.rationale as string } };
}

export const PLAN_REVIEW_DECISION_WORDS = ['approve', 'request_changes', 'cancel'] as const;
export interface DecidePlanReviewRequest { workspace: string; launch_id: string; review_id: string; plan_fingerprint: string; decision: (typeof PLAN_REVIEW_DECISION_WORDS)[number]; corrections?: string; plan_corrections?: string }
/** Kriya's own bound (kriya/policy/approval.py PLAN_REVIEW_CORRECTIONS_MAX_CHARS, code points). */
export const PLAN_CORRECTIONS_MAX_CHARS = 2000;
// eslint-disable-next-line no-control-regex -- control characters other than line break and tab are exactly what is refused
const CORRECTIONS_REFUSED = /[\u0000-\u0008\u000b-\u001f\u007f]/u;
/** Why `text` is not corrections Kriya will record, or null. Nothing is repaired: the renderer trims before sending, so what Kriya records is what was typed. */
export function planCorrectionsProblem(text: unknown): string | null {
  if (typeof text !== 'string' || text.trim().length === 0) return 'Say what Kriya should change in the plan.';
  if (text !== text.trim()) return 'corrections must be trimmed before they are sent';
  if ([...text].length > PLAN_CORRECTIONS_MAX_CHARS) return `Keep the changes under ${PLAN_CORRECTIONS_MAX_CHARS} characters.`;
  if (CORRECTIONS_REFUSED.test(text)) return 'The changes contain a character that cannot be recorded.';
  return null;
}
const PLAN_REVIEW_BASE_KEYS = ['decision', 'launch_id', 'plan_fingerprint', 'review_id', 'workspace'];
/** Plan review decision (PLAN-REVIEW-001): exactly these five fields, plus - for request_changes only, and at least one required with it - the person's
 * `corrections` ("Change what the software must do") and `plan_corrections` ("Change the plan", PLAN-CORRECTION-AUTHORITY-001). */
export function validateDecidePlanReview(v: unknown): ValidationResult<DecidePlanReviewRequest> {
  const extra = isObj(v) ? Object.keys(v).filter((key) => !PLAN_REVIEW_BASE_KEYS.includes(key)) : [];
  if (!isObj(v) || !PLAN_REVIEW_BASE_KEYS.every((key) => key in v) || extra.some((key) => key !== 'corrections' && key !== 'plan_corrections')) return { ok: false, message: 'decidePlanReview takes exactly workspace, launch_id, review_id, plan_fingerprint and decision (and corrections and/or plan_corrections with request_changes only)' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (typeof v.launch_id !== 'string' || !LAUNCH_ID_RE.test(v.launch_id)) return { ok: false, message: 'launch_id must have the shape YYYYMMDDTHHMMSS-xxxxxxxx' };
  if (typeof v.review_id !== 'string' || !REVIEW_ID_RE.test(v.review_id)) return { ok: false, message: 'review_id is malformed' };
  if (typeof v.plan_fingerprint !== 'string' || !COMMAND_FINGERPRINT_RE.test(v.plan_fingerprint)) return { ok: false, message: 'plan_fingerprint is malformed' };
  const decision = PLAN_REVIEW_DECISION_WORDS.find((word) => word === v.decision);
  if (decision === undefined) return { ok: false, message: 'decision must be approve, request_changes or cancel' };
  const base = { workspace: w.value, launch_id: v.launch_id, review_id: v.review_id, plan_fingerprint: v.plan_fingerprint, decision };
  if (decision !== 'request_changes') {
    if (extra.length > 0) return { ok: false, message: `${decision} carries no corrections` };
    return { ok: true, value: base };
  }
  if (extra.length === 0) return { ok: false, message: planCorrectionsProblem(undefined) ?? 'Say what Kriya should change.' };
  for (const key of extra) {
    const problem = planCorrectionsProblem(v[key]);
    if (problem !== null) return { ok: false, message: problem };
  }
  return { ok: true, value: { ...base, ...('corrections' in v ? { corrections: v.corrections as string } : {}), ...('plan_corrections' in v ? { plan_corrections: v.plan_corrections as string } : {}) } };
}

export interface InitializeProjectRequest { workspace: string }
/** Project Setup: exactly {workspace}. There is no field for a setting, a model, a path or file content. */
export function validateInitializeProject(v: unknown): ValidationResult<InitializeProjectRequest> {
  if (!isObj(v) || Object.keys(v).join() !== 'workspace') return { ok: false, message: 'initializeProject takes exactly workspace' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  return { ok: true, value: { workspace: w.value } };
}

export const FINGERPRINT_RE = /^sha256:[0-9a-f]{64}$/;
export interface ApproveConfigurationRequest { workspace: string; fingerprint: string }

/** Configuration approval: exactly {workspace, fingerprint}. There is no field for a setting, a value, a path, a digest to trust or a store location. */
export function validateApproveConfiguration(v: unknown): ValidationResult<ApproveConfigurationRequest> {
  if (!isObj(v) || Object.keys(v).sort().join() !== 'fingerprint,workspace') return { ok: false, message: 'approveConfiguration takes exactly workspace and fingerprint' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (typeof v.fingerprint !== 'string' || !FINGERPRINT_RE.test(v.fingerprint)) return { ok: false, message: 'fingerprint must be the review fingerprint Kriya gave (sha256:<64 hex>)' };
  return { ok: true, value: { workspace: w.value, fingerprint: v.fingerprint } };
}

/** DESKTOP-CONFIG-001: the one typed configuration write ({workspace, base_digest} + exactly one of changes_json / document, optional validate_only). Kriya validates the
 * edits themselves; the host only bounds the shape. */
export type UpdateConfigurationRequest = { workspace: string; base_digest: string; changes_json?: string; document?: string; validate_only?: boolean };
export const CONFIG_CHANGES_MAX = 65536;
export const CONFIG_DOCUMENT_MAX = 262144;
const DIGEST_RE = /^sha256:[0-9a-f]{64}$/;
export function validateUpdateConfiguration(v: unknown): ValidationResult<UpdateConfigurationRequest> {
  if (!isObj(v)) return { ok: false, message: 'updateConfiguration takes an object' };
  const keys = Object.keys(v);
  if (!keys.every((k) => ['workspace', 'base_digest', 'changes_json', 'document', 'validate_only'].includes(k))) return { ok: false, message: 'updateConfiguration accepts only workspace, base_digest, changes_json, document and validate_only' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (typeof v.base_digest !== 'string' || !DIGEST_RE.test(v.base_digest)) return { ok: false, message: 'base_digest must be the digest Kriya gave (sha256:<64 hex>)' };
  const hasChanges = v.changes_json !== undefined; const hasDocument = v.document !== undefined;
  if (hasChanges === hasDocument) return { ok: false, message: 'send exactly one of changes_json or document' };
  if (hasChanges && (typeof v.changes_json !== 'string' || v.changes_json.length < 2 || v.changes_json.length > CONFIG_CHANGES_MAX || v.changes_json.includes('\0'))) return { ok: false, message: `changes_json must be a JSON text of at most ${CONFIG_CHANGES_MAX} characters` };
  if (hasDocument && (typeof v.document !== 'string' || v.document.length > CONFIG_DOCUMENT_MAX || v.document.includes('\0'))) return { ok: false, message: `document must be text of at most ${CONFIG_DOCUMENT_MAX} characters` };
  if (v.validate_only !== undefined && typeof v.validate_only !== 'boolean') return { ok: false, message: 'validate_only must be a boolean' };
  return { ok: true, value: { workspace: w.value, base_digest: v.base_digest, ...(hasChanges ? { changes_json: v.changes_json as string } : { document: v.document as string }), ...(v.validate_only !== undefined ? { validate_only: v.validate_only } : {}) } };
}

/** DESKTOP-CONFIG-001: Qualify models of the open folder's configuration, one after another, after ONE confirmation. Each model is an Ollama tag; Kriya refuses a model the
 * configuration does not bind. At most QUALIFY_MODELS_MAX distinct models (a configuration binds a primary and a short fallback chain). */
export const MODEL_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$/;
export const QUALIFY_MODELS_MAX = 8;
export function validateStartQualification(v: unknown): ValidationResult<{ workspace: string; models: string[] }> {
  if (!isObj(v) || Object.keys(v).sort().join() !== 'models,workspace') return { ok: false, message: 'startQualification takes exactly workspace and models' };
  const w = validateWorkspacePath(v.workspace); if (!w.ok) return w;
  if (!Array.isArray(v.models) || v.models.length < 1 || v.models.length > QUALIFY_MODELS_MAX) return { ok: false, message: `models must list 1 to ${QUALIFY_MODELS_MAX} model names` };
  for (const model of v.models) if (typeof model !== 'string' || !MODEL_NAME_RE.test(model)) return { ok: false, message: 'each model must be an installed model name' };
  if (new Set(v.models).size !== v.models.length) return { ok: false, message: 'models must not repeat a name' };
  return { ok: true, value: { workspace: w.value, models: [...(v.models as string[])] } };
}

export function validateOpenInIde(v: unknown): ValidationResult<{ path: string; line?: number }> {
  if (!isObj(v) || typeof v.path !== 'string' || !v.path.length || v.path.length > LIMITS.pathMax) return { ok: false, message: 'path must be a non-empty string' };
  // eslint-disable-next-line no-control-regex -- control characters are exactly what is refused
  if (/[\u0000-\u001f]/.test(v.path)) return { ok: false, message: 'path contains control characters' };
  if (!Object.keys(v).every((k) => k === 'path' || k === 'line')) return { ok: false, message: 'openInIde accepts only path and line' };
  if ('line' in v && v.line !== undefined) {
    if (typeof v.line !== 'number' || !Number.isInteger(v.line) || v.line < 1 || v.line > 10_000_000) return { ok: false, message: 'line must be a positive integer' };
    return { ok: true, value: { path: v.path, line: v.line } };
  }
  return { ok: true, value: { path: v.path } };
}

/**
 * Which settings the RENDERER may write (Phase 0, owner decision 2026-10-11). `kriyaExecutable` and `configDirectory` are host/operator-owned: they decide WHICH program the
 * app runs and WHICH configuration it discovers, so a (possibly compromised) renderer must never change them. In the cockpit (the shipped product) the renderer may write
 * only harmless UI preferences (`editor`); `workspacePath` is set by the host's own Open Folder path, not typed. The explicitly separate legacy M1 inspector build keeps its
 * narrow compatibility (all four keys) and never ships. Operators set the two keys in the host settings file or, for development, the test harness. (Closing a workspace clears `workspacePath`, which is allowed.)
 */
export const HOST_OWNED_SETTINGS = ['kriyaExecutable', 'configDirectory'] as const;
export function rendererMayWrite(key: SettingKey, uiMode: 'cockpit' | 'inspector', value: string | null): boolean {
  if (uiMode === 'inspector') return true;
  // clearing the remembered workspace (closing it) is harmless; SETTING it is the host's job (Open Folder), never the renderer's
  return key === 'editor' || (key === 'workspacePath' && value === null);
}

export function validateSettingKey(v: unknown): ValidationResult<SettingKey> {
  return typeof v === 'string' && (SETTING_KEYS as readonly string[]).includes(v) ? { ok: true, value: v as SettingKey } : { ok: false, message: 'unknown setting' };
}

export function validateSettingValue(key: SettingKey, v: unknown): ValidationResult<string | null> {
  if (v === null) return key === 'editor' ? { ok: false, message: 'editor cannot be null' } : { ok: true, value: null };
  if (typeof v !== 'string' || v.length > LIMITS.pathMax || v.includes('\0')) return { ok: false, message: 'setting value must be a string' };
  if (key === 'editor' && !(EDITOR_IDS as readonly string[]).includes(v)) return { ok: false, message: `editor must be one of ${EDITOR_IDS.join(', ')}` };
  // eslint-disable-next-line no-control-regex -- control characters are exactly what is refused
  if ((key === 'configDirectory' || key === 'workspacePath' || key === 'kriyaExecutable') && (!v.startsWith('/') || /[\u0000-\u001f]/.test(v))) return { ok: false, message: `${key} must be an absolute path without control characters` };
  return { ok: true, value: v };
}

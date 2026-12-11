import type { ApproveConfigurationRequest, ApproveConfigurationResult, InitializeProjectRequest, InitializeProjectResult, DecideApprovalRequest, DecideApprovalResult, DecideRuntimeCommandRequest, DecideVerifierRepairRequest, DecideVerifierSemanticRequest, DecidePlanReviewRequest, DecideRuntimeCommandResult, ExecutionState, KupEnvelope, KupRequest, StartRunRequest, StartRunResult } from '../model/kup';

/**
 * The ONE host boundary (gate A-2, P-R1). Every capability a host supplies to
 * the shared panels goes through this interface: a KUP query, open in IDE,
 * clipboard, settings. ui/shared never imports Electron or Node; a host
 * (Electron preload, the browser test host, a future IDE plugin) implements
 * this and hands it to <App/>. The wire-level message schema for a real host
 * lives in ui/kup (P-R2, Phase B); this is its TypeScript face.
 */
export type EditorId = 'vscode' | 'intellij' | 'eclipse';

export interface HostSettings {
  editor: EditorId;
  kriyaExecutable: string | null;
  /** The recovery-assessment workspace: travels only as an explicit argument (workspace.status, snapshot.acquire). */
  workspacePath: string | null;
  /** The configuration directory: the child's working directory for every kriya call (kriya.yaml discovery); null = HOME. */
  configDirectory: string | null;
}

export interface OpenInIdeRequest {
  path: string;
  line?: number;
}

export interface OpenInIdeResult {
  ok: boolean;
  editor: EditorId;
  verified: boolean; // false = the host knows the command form is unverified on this machine
  message: string;
}

export interface HostInfo {
  kind: string; // 'electron' | 'browser-test' | ...
  hostVersion: string;
  fixtureMode: boolean;
  /** The validated configuration directory kriya runs in (08 review F-5), or null when invalid; shown in the trust strip. */
  configDirectory: string | null;
  configDirectorySource: 'setting' | 'default_home' | 'invalid';
  configDirectoryProblem: string | null;
  /** Which Kriya backend this host runs and where it comes from (self-contained application, owner GO 2026-12-03). Absent on a host without one (fixture, browser test). */
  backend?: BackendProvenance;
}

/** Host facts only: the operator override (the host-owned kriyaExecutable setting) or the backend bundled in the application, and the bundled backend's verified identity. */
export interface BackendProvenance {
  source: 'bundled' | 'override' | 'development';
  override: string | null;
  /** The executable the host runs now, or null when it cannot run one (then `problem` says why). */
  executable: string | null;
  problem: string | null;
  /** The bundled backend's verdict: null while not known (or not a packaged application). */
  bundled: { available: boolean; problem: string | null; versionLine: string | null; commit: string | null; tree: string | null; python: string | null; signature: string | null; manifestSha256: string | null } | null;
}

/** The answer to "Use the bundled backend" (backend_reset_host.ts): ok, or a closed refusal code; nothing is changed on a refusal. */
export interface UseBundledBackendResult { ok: boolean; code: 'NOT_OVERRIDDEN' | 'BUNDLED_UNAVAILABLE' | 'RUN_ACTIVE' | 'CONFIRMATION_DECLINED' | 'BACKUP_FAILED' | 'IN_FLIGHT' | 'HOST_ERROR' | null; message: string; backup: string | null }

/** The desktop's folder lifecycle (GUI M5). The host owns the NATIVE chooser and the remembered list; it returns paths and nothing else - what a
 * folder is (identity, Git, state) is Kriya's answer (`workspace.describe`). A host without a native chooser (a browser test host) omits it. */
export interface WorkspaceChoice { chosen: boolean; path: string | null; /** RUN_ACTIVE: a run this host started is in progress, so the workspace cannot change (M6). */ refused?: 'RUN_ACTIVE' | null }
/** New Project (end-user experience). The renderer never names where a project is created: the NATIVE chooser returns an opaque token for the parent folder
 * (the path travels for display only) and a later request names only a project NAME; Kriya (`workspace.create`) makes the folder. */
export interface ProjectParentChoice { chosen: boolean; token: string | null; parent: string | null; refused?: 'RUN_ACTIVE' | null }
export interface ProjectCreateResult { created: boolean; path: string | null; code: string | null; message: string | null; reason: string | null }
/** A native notification for one of three durable moments. The host builds the text; only the closed kind and the launch id cross. */
/** A finished run's notification kind follows the backend's requirement truth (one table: presentation.ts requirementTruthWords): verified, applied with verification incomplete, applied with a contradicted requirement, or - for a run that recorded no truth - a neutral completion. There is no kind that says "success" without saying which. */
export type NotifyKind = 'approval_required' | 'runtime_approval_required' | 'run_completed_verified' | 'run_completed_resolved' | 'run_completed_unverified' | 'run_completed_contradicted' | 'run_completed' | 'run_unsuccessful';
export interface NotifyRequest { kind: NotifyKind; launch_id: string }
export interface NotifyResult { shown: boolean; reason: string }
export type MenuCommand = 'openFolder' | 'newProject' | 'showRun' | 'openSettings';
/** Cancel Run: whether the host stopped a process. NOT a claim about the folder: whether it is clean afterwards is Kriya's own answer (`workspace.status`). */
export interface CancelRunResult { cancelled: boolean; reason: string | null }
/** Recover Project: Kriya's own recovery status after `runs recover`, or a closed refusal code when nothing was attempted. `recovered` is true only when Kriya itself reports CLEAN. */
export interface RecoverWorkspaceResult { recovered: boolean; status: string | null; code: string | null; message: string | null; errors: string[] }
export interface WorkspaceHost {
  /** The native folder chooser. Cancelling resolves { chosen: false } and changes nothing. */
  choose(): Promise<WorkspaceChoice>;
  recent(): Promise<string[]>;
  /** Makes an already-validated folder the current workspace and the most recent one; resolves the new recent list. */
  remember(path: string): Promise<string[]>;
  forget(path: string): Promise<string[]>;
  /** New Project, step 1: the native chooser for the PARENT folder. Absent on a host that cannot create projects. */
  chooseProjectParent?(): Promise<ProjectParentChoice>;
  /** New Project, step 2: ask Kriya to create `name` inside the chosen parent. */
  createProject?(request: { token: string; name: string }): Promise<ProjectCreateResult>;
  /** OPEN the workspace's folder itself in the system file manager (Finder) so the person sees the files. The host opens the folder it has open (canonical, never a package); the renderer names no path. Absent on a host that cannot. (Method name kept: it is pinned by the IPC audits.) */
  revealWorkspace?(): Promise<{ revealed: boolean; reason: string | null }>;
  /** Open a TERMINAL at the workspace's folder (macOS). The host opens it at the folder it has open (canonical, never a package); the renderer names no path and nothing is executed in the terminal: the person pastes the verified run command themselves. */
  openTerminal?(): Promise<{ opened: boolean; reason: string | null }>;
  /** Recover Project: the host asks for a native confirmation, then Kriya's `runs recover` on the folder IT has open (no argument, no path). Absent on a host that cannot. */
  recoverWorkspace?(): Promise<RecoverWorkspaceResult>;
  /** Application-menu commands (File > Open Folder...). Returns the unsubscribe function. */
  onMenuCommand(listener: (command: MenuCommand) => void): () => void;
}

/** Start Run (GUI M6). The host launches the ONE Kriya command line for a typed {workspace, goal}; it reports the PROCESS, never the run's outcome (that is
 * Kriya's durable records, read with launch.status and the evidence operations). A host with no execution backend omits it. */
export interface ExecutionHostPort {
  startRun(request: StartRunRequest): Promise<StartRunResult>;
  state(): Promise<ExecutionState>;
  /** Cancel Run: the host stops the run IT started (no argument). Resolves once the process has ended. Absent on a host that cannot. */
  cancelRun?(): Promise<CancelRunResult>;
  /** Review decision (GUI final): the host relays ONE typed decision to the waiting Kriya process over the run's private review channel and reports Kriya's answer. It never decides. */
  decideApproval(request: DecideApprovalRequest): Promise<DecideApprovalResult>;
  /** Runtime-command decision (Demo V2): a DIFFERENT subject from the change review - allowing Kriya to run the exact verification commands it recorded. The host re-proves the pending review, shows a
   * NATIVE confirmation (main process) and only then relays ONE typed decision over the run's private review channel. A native Cancel answers `CONFIRMATION_DECLINED` and sends nothing: the review stays pending. */
  decideRuntimeCommand?(request: DecideRuntimeCommandRequest): Promise<DecideRuntimeCommandResult>;
  /** Verifier-defect repair authorization (owner rulings 2026-11-13): a THIRD subject - the person's semantic decision that the exact verifier Kriya shows conflicts with the canonical contract,
   * authorizing ONE repair of it. The host re-proves the pending review against Kriya's own launch record, shows a NATIVE confirmation (main process) and only then relays ONE typed decision
   * over the run's private review channel. A native Cancel answers `CONFIRMATION_DECLINED` and sends nothing. Absent on a host that cannot: the review is then never offered. */
  decideVerifierRepair?(request: DecideVerifierRepairRequest): Promise<DecideRuntimeCommandResult>;
  /** Verifier semantic review (VERIFIER-SEMANTIC-REVIEW-001): a FOURTH subject - the person's decision whether the expectation of the exact INITIAL generated verifier Kriya shows is correct
   * under the canonical contract, as one of its own three words (`expectation_valid` / `expectation_invalid` / `cannot_decide`; never approve/reject). The host re-proves the pending review
   * and shows a NATIVE confirmation for the two words that carry authority. A native Cancel answers `CONFIRMATION_DECLINED` and sends nothing. Absent on a host that cannot. */
  decideVerifierSemantic?(request: DecideVerifierSemanticRequest): Promise<DecideRuntimeCommandResult>;
  /** Plan review (PLAN-REVIEW-001): the person's decision on Kriya's validated plan before any generation - approve, request_changes (with corrections) or cancel - relayed
   * over the run's private review channel. Absent on a host that cannot: the run is then never paused for it. */
  decidePlanReview?(request: DecidePlanReviewRequest): Promise<DecideRuntimeCommandResult>;
  /** Configuration approval: the host forwards ONE typed request ({workspace, fingerprint of the configuration the person reviewed}) to Kriya's `configuration.approve` and reports Kriya's answer.
   * It never approves "whatever is current", never carries a setting, value or path, and holds no authority: Kriya re-resolves the configuration and refuses (APPROVAL_STALE) if it changed. Absent on a host with no execution backend. */
  approveConfiguration?(request: ApproveConfigurationRequest): Promise<ApproveConfigurationResult>;
  /** Project Setup: the host forwards ONE typed request ({workspace}) to Kriya's `project.initialize`, which creates Kriya's own recommended kriya.yaml in the open folder (never overwriting, approving nothing). No setting, model, path or content can be named. Absent on a host with no execution backend. */
  initializeProject?(request: InitializeProjectRequest): Promise<InitializeProjectResult>;
  /** Ask the host for a native notification (approval waiting / run finished / run ended without success). Absent on a host with none. */
  notify?(request: NotifyRequest): Promise<NotifyResult>;
}

/** DESKTOP-CONFIG-001: the typed configuration write ({workspace, base_digest} + exactly one of changes_json / document). Kriya is the writer and the judge. */
export interface UpdateConfigurationRequest { workspace: string; base_digest: string; changes_json?: string; document?: string; validate_only?: boolean }
/** The host's answer: `data` is Kriya's `configuration.update` answer when ok; otherwise a closed code (CONFIGURATION_STALE, CONFIG_LOAD_FAILED, WORKSPACE_NOT_OPEN, RUN_ACTIVE, ...). */
export interface UpdateConfigurationResult { ok: boolean; data: unknown; code: string | null; message: string | null; reason: string | null }
export interface QualificationStartResult { started: boolean; outcome: 'started' | 'declined' | 'refused'; code: string | null; message: string | null }
/** The qualification PROCESS as the host saw it (never a verdict: whether a model is qualified is Kriya's answer in models.list / execution.preflight). */
export interface QualificationResult { model: string; exit_code: number | null; signal: string | null; diagnostic: string | null }
/** `models` is the sequence one confirmation covered, `model` the one running (or last run), `results` each finished process in order. */
export interface QualificationState { phase: 'idle' | 'running' | 'exited'; workspace: string | null; model: string | null; models: string[]; results: QualificationResult[]; started_at: string | null; ended_at: string | null; exit_code: number | null; signal: string | null; cancelled: boolean; lines: string[]; diagnostic: string | null }
/** DESKTOP-CONFIG-001: configuration management actions of a desktop host. Absent on a host that cannot write configuration. */
export interface ConfigHostPort {
  updateConfiguration(request: UpdateConfigurationRequest): Promise<UpdateConfigurationResult>;
  /** Qualify: the host asks for ONE native confirmation naming every model, then runs Kriya's own `kriya model qualify --model <model>` in the open folder for each, in order. */
  startQualification?(request: { workspace: string; models: string[] }): Promise<QualificationStartResult>;
  qualificationState?(): Promise<QualificationState>;
  cancelQualification?(): Promise<{ cancelled: boolean }>;
  /** Open <open folder>/skills (the project Skills source) in the file manager; the renderer names no path. */
  openSkillsFolder?(): Promise<{ revealed: boolean; reason: string | null }>;
}

export interface HostAdapter {
  workspace?: WorkspaceHost;
  execution?: ExecutionHostPort;
  config?: ConfigHostPort;
  query(request: KupRequest, signal?: AbortSignal): Promise<KupEnvelope>;
  openInIde(request: OpenInIdeRequest): Promise<OpenInIdeResult>;
  copyToClipboard(text: string): Promise<void>;
  getSetting<K extends keyof HostSettings>(key: K): Promise<HostSettings[K] | undefined>;
  setSetting<K extends keyof HostSettings>(key: K, value: HostSettings[K]): Promise<void>;
  hostInfo(): HostInfo;
  /** Clear the operator override so the verified bundled backend runs; the host confirms natively and backs up its settings first. Absent on a host without a bundled backend. */
  useBundledBackend?(): Promise<UseBundledBackendResult>;
}

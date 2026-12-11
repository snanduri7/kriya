import type { ConfigHostPort, QualificationStartResult, QualificationState, UpdateConfigurationRequest, UpdateConfigurationResult, UseBundledBackendResult, CancelRunResult, RecoverWorkspaceResult, ExecutionHostPort, ExecutionState, HostAdapter, HostInfo, HostSettings, KupEnvelope, KupRequest, MenuCommand, DecideApprovalRequest, DecideApprovalResult, DecideRuntimeCommandRequest, DecideVerifierRepairRequest, DecideVerifierSemanticRequest, DecidePlanReviewRequest, DecideRuntimeCommandResult, ApproveConfigurationRequest, ApproveConfigurationResult, InitializeProjectRequest, InitializeProjectResult, StartRunRequest, StartRunResult, OpenInIdeRequest, OpenInIdeResult, WorkspaceChoice, WorkspaceHost, ProjectParentChoice, ProjectCreateResult, NotifyRequest, NotifyResult } from '@kriya-ui/shared';

export interface KriyaHostBridge {
  query(request: unknown): Promise<unknown>;
  openInIde(request: unknown): Promise<unknown>;
  copyToClipboard(text: string): Promise<void>;
  getSetting(key: string): Promise<unknown>;
  setSetting(key: string, value: unknown): Promise<void>;
  hostInfo(): Promise<unknown>;
  chooseWorkspace(): Promise<unknown>;
  recentWorkspaces(): Promise<unknown>;
  rememberWorkspace(path: string): Promise<unknown>;
  forgetWorkspace(path: string): Promise<unknown>;
  chooseProjectParent(): Promise<unknown>;
  createProject(request: unknown): Promise<unknown>;
  revealWorkspace(): Promise<unknown>;
  openTerminal(): Promise<unknown>;
  cancelRun(): Promise<unknown>;
  recoverWorkspace(): Promise<unknown>;
  startRun(request: unknown): Promise<unknown>;
  executionState(): Promise<unknown>;
  decideApproval(request: unknown): Promise<unknown>;
  decideRuntimeCommand(request: unknown): Promise<unknown>;
  decideVerifierRepair(request: unknown): Promise<unknown>;
  decideVerifierSemantic(request: unknown): Promise<unknown>;
  decidePlanReview(request: unknown): Promise<unknown>;
  approveConfiguration(request: unknown): Promise<unknown>;
  initializeProject(request: unknown): Promise<unknown>;
  updateConfiguration(request: unknown): Promise<unknown>;
  startQualification(request: unknown): Promise<unknown>;
  qualificationState(): Promise<unknown>;
  cancelQualification(): Promise<unknown>;
  openSkillsFolder(): Promise<unknown>;
  useBundledBackend(): Promise<unknown>;
  notifyRun(request: unknown): Promise<unknown>;
  onMenuCommand(listener: (command: MenuCommand) => void): () => void;
  measureMode: boolean;
}

/** HostAdapter over the preload bridge. The renderer has no other capability (contextIsolation + sandbox). */
export class ElectronHostAdapter implements HostAdapter {
  readonly workspace: WorkspaceHost;
  readonly execution: ExecutionHostPort;
  readonly config: ConfigHostPort;
  constructor(private bridge: KriyaHostBridge, private info: HostInfo) {
    this.workspace = {
      choose: () => bridge.chooseWorkspace() as Promise<WorkspaceChoice>,
      recent: () => bridge.recentWorkspaces() as Promise<string[]>,
      remember: (path) => bridge.rememberWorkspace(path) as Promise<string[]>,
      forget: (path) => bridge.forgetWorkspace(path) as Promise<string[]>,
      chooseProjectParent: () => bridge.chooseProjectParent() as Promise<ProjectParentChoice>,
      createProject: (request) => bridge.createProject(request) as Promise<ProjectCreateResult>,
      revealWorkspace: () => bridge.revealWorkspace() as Promise<{ revealed: boolean; reason: string | null }>,
      openTerminal: () => bridge.openTerminal() as Promise<{ opened: boolean; reason: string | null }>,
      recoverWorkspace: () => bridge.recoverWorkspace() as Promise<RecoverWorkspaceResult>,
      onMenuCommand: (listener) => bridge.onMenuCommand(listener),
    };
    this.execution = {
      startRun: (request: StartRunRequest) => bridge.startRun(request) as Promise<StartRunResult>,
      state: () => bridge.executionState() as Promise<ExecutionState>,
      cancelRun: () => bridge.cancelRun() as Promise<CancelRunResult>,
      decideApproval: (request: DecideApprovalRequest) => bridge.decideApproval(request) as Promise<DecideApprovalResult>,
      decideRuntimeCommand: (request: DecideRuntimeCommandRequest) => bridge.decideRuntimeCommand(request) as Promise<DecideRuntimeCommandResult>,
      decideVerifierRepair: (request: DecideVerifierRepairRequest) => bridge.decideVerifierRepair(request) as Promise<DecideRuntimeCommandResult>,
      decideVerifierSemantic: (request: DecideVerifierSemanticRequest) => bridge.decideVerifierSemantic(request) as Promise<DecideRuntimeCommandResult>,
      decidePlanReview: (request: DecidePlanReviewRequest) => bridge.decidePlanReview(request) as Promise<DecideRuntimeCommandResult>,
      approveConfiguration: (request: ApproveConfigurationRequest) => bridge.approveConfiguration(request) as Promise<ApproveConfigurationResult>,
      initializeProject: (request: InitializeProjectRequest) => bridge.initializeProject(request) as Promise<InitializeProjectResult>,
      notify: (request: NotifyRequest) => bridge.notifyRun(request) as Promise<NotifyResult>,
    };
    this.config = {
      updateConfiguration: (request: UpdateConfigurationRequest) => bridge.updateConfiguration(request) as Promise<UpdateConfigurationResult>,
      startQualification: (request) => bridge.startQualification(request) as Promise<QualificationStartResult>,
      qualificationState: () => bridge.qualificationState() as Promise<QualificationState>,
      cancelQualification: () => bridge.cancelQualification() as Promise<{ cancelled: boolean }>,
      openSkillsFolder: () => bridge.openSkillsFolder() as Promise<{ revealed: boolean; reason: string | null }>,
    };
  }
  static async create(bridge: KriyaHostBridge): Promise<ElectronHostAdapter> {
    const info = (await bridge.hostInfo()) as HostInfo;
    return new ElectronHostAdapter(bridge, info);
  }
  query(request: KupRequest): Promise<KupEnvelope> { return this.bridge.query(request) as Promise<KupEnvelope>; }
  openInIde(request: OpenInIdeRequest): Promise<OpenInIdeResult> { return this.bridge.openInIde(request) as Promise<OpenInIdeResult>; }
  copyToClipboard(text: string): Promise<void> { return this.bridge.copyToClipboard(text); }
  getSetting<K extends keyof HostSettings>(key: K): Promise<HostSettings[K] | undefined> { return this.bridge.getSetting(key) as Promise<HostSettings[K] | undefined>; }
  async setSetting<K extends keyof HostSettings>(key: K, value: HostSettings[K]): Promise<void> {
    await this.bridge.setSetting(key, value);
    this.info = (await this.bridge.hostInfo()) as HostInfo;
  }
  hostInfo(): HostInfo { return this.info; }
  async useBundledBackend(): Promise<UseBundledBackendResult> {
    const result = (await this.bridge.useBundledBackend()) as UseBundledBackendResult;
    this.info = (await this.bridge.hostInfo()) as HostInfo;
    return result;
  }
}

/**
 * The ONE typed provider contract every module consumes. Two implementations exist and satisfy the same contract tests:
 * KriyaProvider (production, supported Kriya read APIs) and FixtureProvider (development and tests only). A module never knows
 * which one it holds, and never contains separate "real" and "fake" logic.
 */
import type {
  Capabilities, EvidenceCallContent, EvidenceChangeContent, EvidenceManifest, EvidenceRecords, EvidenceVerify, HistoryList, RunDetail, SnapshotAcquireResult, SnapshotList, SnapshotVerify, WorkspaceDescribe, WorkspaceStatus, ExecutionPreflight, LaunchStatus, RunLog, ExecutionContext, ExecutionModelProbe, ConfigurationApprovalStatus, ChangeApprovalReview, RuntimeCommandReview, GoalClarificationStatus, GoalClarificationPending, GoalClarificationAnswerSet, SkillsList, SkillsDescribe, ToolsList, ToolsDescribe, ToolsApprovalState, MrList, MrStatus, ProjectRecommendation, ConfigurationDocument, ModelsList,
} from '../../model/kup';
import type { BackendProvenance, ConfigHostPort, ExecutionHostPort, HostSettings, OpenInIdeResult, UseBundledBackendResult, WorkspaceHost } from '../../host/HostAdapter';
import type { Provenance } from './evidence';

export type ProviderKind = 'kriya' | 'fixture';

export interface ProviderError {
  /** A KUP error code, or one the provider mints: HOST_ERROR (transport), INVALID_RESPONSE (not a valid KUP envelope for the operation). */
  code: string;
  message: string;
  /** The typed extras Kriya returned (status, broken_seq, head_then, ...), verbatim. */
  extra: Record<string, unknown>;
}

export type ProviderResult<T> = { ok: true; data: T; provenance: Provenance } | { ok: false; error: ProviderError };

export interface RecordsQuery {
  unit?: string; phase?: string; role?: string; attempt?: number; fromSeq?: number; kind?: string[]; limit?: number; cursor?: string;
}

export interface ChangeContentQuery {
  /** The seq of the recorded candidate.change record. */
  seq: number;
  /** Which kept part of it: diff, before, after, proposed or attempted_edits. Kriya classifies the key; an unlisted key is never served. */
  part: string;
}

/** One answer as the person gave it: a suggested option (by the id Kriya gave it) or their own words - never both. */
export type ClarificationAnswerInput = { question_id: string; option_id: string } | { question_id: string; text: string };

export interface UIProvider {
  readonly kind: ProviderKind;
  capabilities(signal?: AbortSignal): Promise<ProviderResult<Capabilities>>;
  listSnapshots(signal?: AbortSignal): Promise<ProviderResult<SnapshotList>>;
  acquireSnapshot(workspace?: string): Promise<ProviderResult<SnapshotAcquireResult>>;
  verifySnapshot(snapshotId: string, signal?: AbortSignal): Promise<ProviderResult<SnapshotVerify>>;
  /** `workspace`: only the runs whose evidence manifest records that workspace (Kriya decides; the result's workspace_scope says what was set aside). */
  listRuns(snapshotId: string, page?: { limit?: number; cursor?: string; workspace?: string }, signal?: AbortSignal): Promise<ProviderResult<HistoryList>>;
  runDetail(snapshotId: string, runId: string, signal?: AbortSignal): Promise<ProviderResult<RunDetail>>;
  workspaceStatus(workspace: string, signal?: AbortSignal): Promise<ProviderResult<WorkspaceStatus>>;
  /** Kriya's read-only facts about a folder (identity, Git, recovery status, state directory). Never classifies the folder. */
  describeWorkspace(workspace: string, signal?: AbortSignal): Promise<ProviderResult<WorkspaceDescribe>>;
  /** What a run in this folder would be, resolved by Kriya as a terminal `kriya generate` there would be (configuration, state directory, models, authority). */
  executionPreflight(workspace: string, signal?: AbortSignal): Promise<ProviderResult<ExecutionPreflight>>;
  /** Which operator-controlled settings of this folder need an approval and whether a current approval covers them: NAMES only, a review fingerprint, never a value. */
  configurationApprovalStatus(workspace: string, signal?: AbortSignal): Promise<ProviderResult<ConfigurationApprovalStatus>>;
  /** The EXACT proposed change of one review, proved by Kriya against the review's digests (approval-scoped; not the evidence store and not content_visibility). A refusal is a typed error and nothing is shown as a diff. */
  changeApprovalReview(workspace: string, launchId: string, reviewId: string, signal?: AbortSignal): Promise<ProviderResult<ChangeApprovalReview>>;
  /** The EXACT recorded command set of one runtime-command review (commands in order, where they run, input channel), re-proved by Kriya against the command fingerprint the review is bound to. A refusal is a typed error and no command is shown. */
  runtimeCommandReview(workspace: string, launchId: string, reviewId: string, signal?: AbortSignal): Promise<ProviderResult<RuntimeCommandReview>>;
  /** GOAL-CLARIFICATION-001: the validated questions a run stopped for (model-proposed SUGGESTIONS, never facts) and, once submitted, the person's answers. Read-only. */
  clarificationStatus(workspace: string, runId: string, signal?: AbortSignal): Promise<ProviderResult<GoalClarificationStatus>>;
  /** GOAL-CLARIFICATION-001: this folder's stopped runs still waiting on the person (Kriya's durable records - how a restarted window finds them). Read-only. */
  clarificationPending(workspace: string, signal?: AbortSignal): Promise<ProviderResult<GoalClarificationPending>>;
  /** GOAL-CLARIFICATION-001: the person's answers, written ONCE by Kriya after it validated every one against the persisted questions. Never a security approval; starts nothing. */
  clarificationAnswer(workspace: string, runId: string, answers: ClarificationAnswerInput[]): Promise<ProviderResult<GoalClarificationAnswerSet>>;
  /** The Skills, tools and per-role model routing a run in this folder would have (configuration/file-derived; starts nothing). */
  executionContext(workspace: string, signal?: AbortSignal): Promise<ProviderResult<ExecutionContext>>;
  /** One bounded probe of the configured local model server(s): is it answering, and does it serve each configured model. */
  executionModelProbe(workspace: string, signal?: AbortSignal): Promise<ProviderResult<ExecutionModelProbe>>;
  /** Skills a run in this folder would load, as descriptors (identity is the skill id, never a path; read-only; starts nothing). */
  skillsList(workspace: string, signal?: AbortSignal): Promise<ProviderResult<SkillsList>>;
  skillsDescribe(workspace: string, skillId: string, signal?: AbortSignal): Promise<ProviderResult<SkillsDescribe>>;
  /** Configured MCP servers and enabled plugins as descriptors (read-only; never starts a server, never carries a secret). */
  toolsList(workspace: string, signal?: AbortSignal): Promise<ProviderResult<ToolsList>>;
  toolsDescribe(workspace: string, toolId: string, signal?: AbortSignal): Promise<ProviderResult<ToolsDescribe>>;
  /** What the durable approval store can say about one tool without starting it: NOT_APPROVED or UNKNOWN, never approved. */
  toolsApprovalState(workspace: string, toolId: string, signal?: AbortSignal): Promise<ProviderResult<ToolsApprovalState>>;
  /** DESKTOP-ONBOARDING-001: what Project Setup would write (Kriya's qualified profile, the exact document) and whether its models are qualified on this host NOW.
   * Read-only; `workspace` optional (absent = the host-level answer). Only offered when `capabilities.operations` lists `project.recommendation`. */
  projectRecommendation(workspace?: string, signal?: AbortSignal): Promise<ProviderResult<ProjectRecommendation>>;
  /** The recorded multi-repository changes (the MR coordinator's durable records), most recent first. Read-only; no folder needed. */
  mrList(signal?: AbortSignal): Promise<ProviderResult<MrList>>;
  /** One change: per-repository states, digests and results, the approval store's verdict, events, and the next actions the backend allows. */
  mrStatus(mrId: string, signal?: AbortSignal): Promise<ProviderResult<MrStatus>>;
  /** One desktop launch read back from Kriya's durable records (launch record, RunRecord, evidence store, workspace lock). */
  launchStatus(workspace: string, launchId: string, signal?: AbortSignal): Promise<ProviderResult<LaunchStatus>>;
  /** One bounded page of a run's REAL application log (KUP `run.log`), already redacted by the backend; `cursor` is the previous page's `next_cursor`. */
  runLog(runId: string, page?: { cursor?: string; limit?: number }, signal?: AbortSignal): Promise<ProviderResult<RunLog>>;
  /** DESKTOP-CONFIG-001: the folder's own kriya.yaml as Kriya reads it (path, digest, text), the model bindings and Skills a run resolves, each field's effect. Read-only. */
  configurationDocument(workspace: string, signal?: AbortSignal): Promise<ProviderResult<ConfigurationDocument>>;
  /** DESKTOP-CONFIG-001: installed models of the folder's local Ollama server and the configured bindings' qualification status (no inference). */
  modelsList(workspace: string, signal?: AbortSignal): Promise<ProviderResult<ModelsList>>;
  /** DESKTOP-CONFIG-001: the host's configuration actions (save through Kriya, Qualify, open the Skills folder); null when the host has none. */
  readonly config: ConfigHostPort | null;
  /** The host's Start Run port; null when this host cannot execute (a browser test host, the fixture stand-in). */
  readonly execution: ExecutionHostPort | null;
  /** The desktop folder lifecycle (native chooser, remembered folders, menu commands); null when the host has none. */
  readonly desktop: WorkspaceHost | null;
  /** Which Kriya backend the host runs and where it comes from (Settings -> This computer); null when the host reports none (fixture, browser test). */
  backend(): BackendProvenance | null;
  /** "Use the bundled backend": clears the operator override after the host's NATIVE confirmation and settings backup; null when the host cannot. */
  readonly useBundledBackend: (() => Promise<UseBundledBackendResult>) | null;
  /** `fromTrace`: `runId` is a trace row id (as listRuns returns it) and the evidence run id is resolved by Kriya from that row's recorded
   * event (needs `snapshotId`). Trace ids and evidence ids differ in every real store, so a module never assumes they are equal. */
  evidenceManifest(runId: string, options?: { snapshotId?: string; fromTrace?: boolean }, signal?: AbortSignal): Promise<ProviderResult<EvidenceManifest>>;
  evidenceVerify(runId: string, signal?: AbortSignal): Promise<ProviderResult<EvidenceVerify>>;
  evidenceRecords(runId: string, query?: RecordsQuery, signal?: AbortSignal): Promise<ProviderResult<EvidenceRecords>>;
  /** ONE authorized part of ONE recorded candidate change. Kriya decides (content_visibility, class table, caps); a refusal is a typed error. */
  evidenceChangeContent(runId: string, query: ChangeContentQuery, signal?: AbortSignal): Promise<ProviderResult<EvidenceChangeContent>>;
  /** ONE authorized part of ONE recorded model request (what the model was shown). Same authority and refusals as evidenceChangeContent. */
  evidenceCallContent(runId: string, query: ChangeContentQuery, signal?: AbortSignal): Promise<ProviderResult<EvidenceCallContent>>;
  /** Host affordances (M1 parity): open a recorded file path in the configured editor (the host resolves it against the open workspace), and copy text. */
  openInEditor(path: string, line?: number): Promise<OpenInIdeResult>;
  copyText(text: string): Promise<void>;
  getSetting<K extends keyof HostSettings>(key: K): Promise<HostSettings[K] | undefined>;
  setSetting<K extends keyof HostSettings>(key: K, value: HostSettings[K]): Promise<void>;
}

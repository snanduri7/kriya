/**
 * @kriya-ui/kup - KUP v1 contract for TypeScript consumers (06 Phase B). Types and validators are GENERATED from
 * ui/kup/schema (`npm run generate -w @kriya-ui/kup`); this module only adds the ergonomic wrappers. No dependency:
 * the validators are precompiled Ajv code with its one helper inlined, so they run under a CSP without eval.
 */
import type { ErrorObject } from 'ajv';
import type { Envelope, KupRequest, OpenInIdeRequest, OpenInIdeResult, HostInfo, Capabilities, HistoryList, RunDetail, Prompt, WorkspaceStatus, WorkspaceDescribe, ExecutionPreflight, LaunchStatus, RunLog, WorkspaceCreate, ExecutionContext, ExecutionModelProbe, SkillsList, SkillsDescribe, ToolsList, ToolsDescribe, ToolsApprovalState, MrList, MrStatus, ConfigurationApprovalStatus, ConfigurationApprove, ConfigurationDocument, ModelsList, ConfigurationUpdate, ChangeApprovalReview, RuntimeCommandReview, GoalClarificationStatus, GoalClarificationPending, GoalClarificationAnswerSet, ProjectRecommendation, ProjectInitialize, InitializeProjectRequest, InitializeProjectResult, ApproveConfigurationRequest, ApproveConfigurationResult, WorkspaceChoice, RecentWorkspaces, StartRunRequest, StartRunResult, ExecutionState, DecideApprovalRequest, DecideApprovalResult, DecideRuntimeCommandRequest, DecideVerifierRepairRequest, DecideVerifierSemanticRequest, DecideRuntimeCommandResult, Section, RunEvent, Availability, Consistency, SnapshotSummary, SnapshotAcquireResult, SnapshotList, SnapshotPrune, SnapshotVerify, EvidenceManifest, EvidenceVerify, EvidenceRecords, EvidenceChangeContent, EvidenceCallContent } from '../generated/ts/kup';
import * as validators from '../generated/validators.mjs';

export * from '../generated/ts/kup';
export const KUP_SCHEMA_VERSION = 1 as const;
export const KUP_OPERATIONS = ['capabilities', 'history.list', 'history.detail', 'history.prompt', 'workspace.status', 'workspace.describe', 'execution.preflight', 'launch.status', 'run.log', 'workspace.create', 'execution.context', 'execution.model_probe', 'skills.list', 'skills.describe', 'tools.list', 'tools.describe', 'tools.approval_state', 'configuration.approval_status', 'configuration.approve', 'configuration.document', 'configuration.update', 'models.list', 'project.recommendation', 'project.initialize', 'change_approval.review', 'runtime_command.review', 'clarification.status', 'clarification.pending', 'clarification.answer', 'mr.list', 'mr.status', 'snapshot.acquire', 'snapshot.list', 'snapshot.prune', 'snapshot.verify', 'evidence.manifest', 'evidence.verify', 'evidence.records', 'evidence.change_content', 'evidence.call_content'] as const;
/** Closed vocabulary (gate). HOST_ERROR is minted by a host for transport failures. */
export const KUP_ERROR_CODES = ['UNSUPPORTED_SCHEMA_VERSION', 'INVALID_RESPONSE', 'INVALID_REQUEST', 'STORE_BUSY', 'READ_ONLY_UNAVAILABLE', 'RESPONSE_TOO_LARGE', 'CONFIG_AUTHORITY_REFUSED', 'CONFIG_LOAD_FAILED', 'SNAPSHOT_MISSING', 'SNAPSHOT_UNAVAILABLE', 'SNAPSHOT_FAILED', 'SNAPSHOT_TOO_LARGE', 'SNAPSHOT_CORRUPT', 'ACQUISITION_IN_PROGRESS', 'ACQUISITION_REFUSED_RUN_ACTIVE', 'EVIDENCE_STORE_UNREADABLE', 'EVIDENCE_SCHEMA_UNSUPPORTED', 'EVIDENCE_STORE_NOT_FOUND', 'EVIDENCE_VERIFY_FAILED', 'EVIDENCE_HEAD_CHANGED', 'EVIDENCE_CONTENT_POLICY', 'EVIDENCE_CONTENT_UNAVAILABLE', 'EVIDENCE_BLOB_TOO_LARGE', 'WORKSPACE_UNAVAILABLE', 'LAUNCH_NOT_FOUND', 'APPROVAL_STALE', 'APPROVAL_UNAVAILABLE', 'REVIEW_NOT_FOUND', 'REVIEW_DIFF_UNAVAILABLE', 'REVIEW_DIFF_UNVERIFIED', 'REVIEW_COMMAND_UNVERIFIED', 'CONFIGURATION_STALE', 'HOST_ERROR'] as const;
export const CONSISTENCY_KINDS = ['snapshot_copy', 'live_observation', 'not_applicable', 'sealed_store'] as const;
export const DATABASE_STATES = ['missing', 'hot_journal', 'locked', 'readonly_directory', 'unreadable', 'not_a_database'] as const;
export const SNAPSHOT_ID_RE = /^\d{8}T\d{12}Z-[0-9a-f]{8}$/;
export const AVAILABILITY_STATES: readonly Availability[] = ['recorded', 'not_recorded', 'unreadable', 'excluded', 'unsupported'];

/** A typed envelope: the generated Envelope with `data` narrowed to the operation payload (or null).
 * (An intersection, not Omit: Omit over an interface with an index signature widens every key to unknown.) */
export type KupEnvelope<T = unknown> = Envelope & { data: T | null };

type Validator = ((value: unknown) => boolean) & { errors?: ErrorObject[] | null };
const v = validators as unknown as Record<string, Validator>;

export interface ValidationFailure { ok: false; errors: string[] }
export type Validation<T> = { ok: true; value: T } | ValidationFailure;

function run<T>(name: string, value: unknown): Validation<T> {
  const fn = v[name];
  if (!fn) throw new Error(`no generated validator ${name}`);
  if (fn(value)) return { ok: true, value: value as T };
  return { ok: false, errors: (fn.errors ?? []).map((e) => `${e.instancePath || '/'} ${e.message ?? ''}${e.params && 'additionalProperty' in e.params ? ` (${String(e.params.additionalProperty)})` : ''}`.trim()) };
}

export const validate = {
  envelope: (x: unknown) => run<Envelope>('validateEnvelope', x),
  capabilities: (x: unknown) => run<Capabilities>('validateCapabilities', x),
  historyList: (x: unknown) => run<HistoryList>('validateHistoryList', x),
  runDetail: (x: unknown) => run<RunDetail>('validateRunDetail', x),
  runEvent: (x: unknown) => run<RunEvent>('validateRunEvent', x),
  prompt: (x: unknown) => run<Prompt>('validatePrompt', x),
  workspaceStatus: (x: unknown) => run<WorkspaceStatus>('validateWorkspaceStatus', x),
  workspaceDescribe: (x: unknown) => run<WorkspaceDescribe>('validateWorkspaceDescribe', x),
  executionPreflight: (x: unknown) => run<ExecutionPreflight>('validateExecutionPreflight', x),
  launchStatus: (x: unknown) => run<LaunchStatus>('validateLaunchStatus', x),
  runLog: (x: unknown) => run<RunLog>('validateRunLog', x),
  workspaceCreate: (x: unknown) => run<WorkspaceCreate>('validateWorkspaceCreate', x),
  executionContext: (x: unknown) => run<ExecutionContext>('validateExecutionContext', x),
  executionModelProbe: (x: unknown) => run<ExecutionModelProbe>('validateExecutionModelProbe', x),
  skillsList: (x: unknown) => run<SkillsList>('validateSkillsList', x),
  mrList: (x: unknown) => run<MrList>('validateMrList', x),
  mrStatus: (x: unknown) => run<MrStatus>('validateMrStatus', x),
  skillsDescribe: (x: unknown) => run<SkillsDescribe>('validateSkillsDescribe', x),
  toolsList: (x: unknown) => run<ToolsList>('validateToolsList', x),
  toolsDescribe: (x: unknown) => run<ToolsDescribe>('validateToolsDescribe', x),
  toolsApprovalState: (x: unknown) => run<ToolsApprovalState>('validateToolsApprovalState', x),
  configurationApprovalStatus: (x: unknown) => run<ConfigurationApprovalStatus>('validateConfigurationApprovalStatus', x),
  configurationApprove: (x: unknown) => run<ConfigurationApprove>('validateConfigurationApprove', x),
  changeApprovalReview: (x: unknown) => run<ChangeApprovalReview>('validateChangeApprovalReview', x),
  runtimeCommandReview: (x: unknown) => run<RuntimeCommandReview>('validateRuntimeCommandReview', x),
  configurationDocument: (x: unknown) => run<ConfigurationDocument>('validateConfigurationDocument', x),
  modelsList: (x: unknown) => run<ModelsList>('validateModelsList', x),
  configurationUpdate: (x: unknown) => run<ConfigurationUpdate>('validateConfigurationUpdate', x),
  goalClarificationStatus: (x: unknown) => run<GoalClarificationStatus>('validateGoalClarificationStatus', x),
  goalClarificationPending: (x: unknown) => run<GoalClarificationPending>('validateGoalClarificationPending', x),
  goalClarificationAnswerSet: (x: unknown) => run<GoalClarificationAnswerSet>('validateGoalClarificationAnswerSet', x),
  projectRecommendation: (x: unknown) => run<ProjectRecommendation>('validateProjectRecommendation', x),
  projectInitialize: (x: unknown) => run<ProjectInitialize>('validateProjectInitialize', x),
  initializeProjectRequest: (x: unknown) => run<InitializeProjectRequest>('validateInitializeProjectRequest', x),
  initializeProjectResult: (x: unknown) => run<InitializeProjectResult>('validateInitializeProjectResult', x),
  approveConfigurationRequest: (x: unknown) => run<ApproveConfigurationRequest>('validateApproveConfigurationRequest', x),
  approveConfigurationResult: (x: unknown) => run<ApproveConfigurationResult>('validateApproveConfigurationResult', x),
  workspaceChoice: (x: unknown) => run<WorkspaceChoice>('validateWorkspaceChoice', x),
  recentWorkspaces: (x: unknown) => run<RecentWorkspaces>('validateRecentWorkspaces', x),
  startRunRequest: (x: unknown) => run<StartRunRequest>('validateStartRunRequest', x),
  startRunResult: (x: unknown) => run<StartRunResult>('validateStartRunResult', x),
  executionState: (x: unknown) => run<ExecutionState>('validateExecutionState', x),
  decideApprovalRequest: (x: unknown) => run<DecideApprovalRequest>('validateDecideApprovalRequest', x),
  decideApprovalResult: (x: unknown) => run<DecideApprovalResult>('validateDecideApprovalResult', x),
  decideRuntimeCommandRequest: (x: unknown) => run<DecideRuntimeCommandRequest>('validateDecideRuntimeCommandRequest', x),
  decideRuntimeCommandResult: (x: unknown) => run<DecideRuntimeCommandResult>('validateDecideRuntimeCommandResult', x),
  decideVerifierRepairRequest: (x: unknown) => run<DecideVerifierRepairRequest>('validateDecideVerifierRepairRequest', x),
  decideVerifierSemanticRequest: (x: unknown) => run<DecideVerifierSemanticRequest>('validateDecideVerifierSemanticRequest', x),
  section: (x: unknown) => run<Section>('validateSection', x),
  kupRequest: (x: unknown) => run<KupRequest>('validateKupRequest', x),
  openInIdeRequest: (x: unknown) => run<OpenInIdeRequest>('validateOpenInIdeRequest', x),
  openInIdeResult: (x: unknown) => run<OpenInIdeResult>('validateOpenInIdeResult', x),
  hostInfo: (x: unknown) => run<HostInfo>('validateHostInfo', x),
  consistency: (x: unknown) => run<Consistency>('validateConsistency', x),
  snapshotSummary: (x: unknown) => run<SnapshotSummary>('validateSnapshotSummary', x),
  snapshotAcquireResult: (x: unknown) => run<SnapshotAcquireResult>('validateSnapshotAcquireResult', x),
  snapshotList: (x: unknown) => run<SnapshotList>('validateSnapshotList', x),
  snapshotPrune: (x: unknown) => run<SnapshotPrune>('validateSnapshotPrune', x),
  snapshotVerify: (x: unknown) => run<SnapshotVerify>('validateSnapshotVerify', x),
  evidenceManifest: (x: unknown) => run<EvidenceManifest>('validateEvidenceManifest', x),
  evidenceVerify: (x: unknown) => run<EvidenceVerify>('validateEvidenceVerify', x),
  evidenceRecords: (x: unknown) => run<EvidenceRecords>('validateEvidenceRecords', x),
  evidenceChangeContent: (x: unknown) => run<EvidenceChangeContent>('validateEvidenceChangeContent', x),
  evidenceCallContent: (x: unknown) => run<EvidenceCallContent>('validateEvidenceCallContent', x),
};

/** Validate the payload of an envelope by its operation (the envelope itself must already be valid). */
export function validateData(operation: string, data: unknown): Validation<unknown> {
  switch (operation) {
    case 'capabilities': return validate.capabilities(data);
    case 'history.list': return validate.historyList(data);
    case 'history.detail': return validate.runDetail(data);
    case 'history.prompt': return validate.prompt(data);
    case 'workspace.status': return validate.workspaceStatus(data);
    case 'workspace.describe': return validate.workspaceDescribe(data);
    case 'execution.preflight': return validate.executionPreflight(data);
    case 'launch.status': return validate.launchStatus(data);
    case 'run.log': return validate.runLog(data);
    case 'workspace.create': return validate.workspaceCreate(data);
    case 'execution.context': return validate.executionContext(data);
    case 'execution.model_probe': return validate.executionModelProbe(data);
    case 'skills.list': return validate.skillsList(data);
    case 'skills.describe': return validate.skillsDescribe(data);
    case 'tools.list': return validate.toolsList(data);
    case 'tools.describe': return validate.toolsDescribe(data);
    case 'tools.approval_state': return validate.toolsApprovalState(data);
    case 'configuration.approval_status': return validate.configurationApprovalStatus(data);
    case 'configuration.approve': return validate.configurationApprove(data);
    case 'change_approval.review': return validate.changeApprovalReview(data);
    case 'runtime_command.review': return validate.runtimeCommandReview(data);
    case 'configuration.document': return validate.configurationDocument(data);
    case 'models.list': return validate.modelsList(data);
    case 'configuration.update': return validate.configurationUpdate(data);
    case 'clarification.status': return validate.goalClarificationStatus(data);
    case 'clarification.pending': return validate.goalClarificationPending(data);
    case 'clarification.answer': return validate.goalClarificationAnswerSet(data);
    case 'mr.list': return validate.mrList(data);
    case 'mr.status': return validate.mrStatus(data);
    case 'project.recommendation': return validate.projectRecommendation(data);
    case 'project.initialize': return validate.projectInitialize(data);
    case 'snapshot.acquire': return validate.snapshotAcquireResult(data);
    case 'snapshot.list': return validate.snapshotList(data);
    case 'snapshot.prune': return validate.snapshotPrune(data);
    case 'snapshot.verify': return validate.snapshotVerify(data);
    case 'evidence.manifest': return validate.evidenceManifest(data);
    case 'evidence.verify': return validate.evidenceVerify(data);
    case 'evidence.records': return validate.evidenceRecords(data);
    case 'evidence.change_content': return validate.evidenceChangeContent(data);
    case 'evidence.call_content': return validate.evidenceCallContent(data);
    default: return { ok: false, errors: [`unknown operation ${operation}`] };
  }
}

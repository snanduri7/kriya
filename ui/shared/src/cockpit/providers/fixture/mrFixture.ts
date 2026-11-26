/**
 * FIXTURE DATA (development and tests only): multi-repository changes in the exact shape Kriya's `mr.list` / `mr.status` answer
 * (kriya/application/mr_status.py). The APPLIED change mirrors MR-2 run 9's recorded coordination record (commons-lang -> commons-text,
 * owner-approved, applied; paths replaced by /fixture paths); the others show the states a person must act on or inspect.
 */
import type { MrChange, MrList } from '../../../model/kup';

export type FixtureMrMode = 'none' | 'run9' | 'mixed' | 'unavailable';

const D = (c: string) => c.repeat(64);
const phase = (status: string, runId: string, codes: string[] = [], gates: boolean | null = true) => ({ run_id: runId, status, failure_category: null, reason_codes: codes, quality_gates_passed: gates });

const RUN9_ID = '9d96f815db1378a8a8334cda754cb59d52a89fc270bd12abb6bf901222579644';
const READY_ID = D('b');
const RECOVERY_ID = D('c');

function repository(name: string, order: number, state: string, files: string[], apply: ReturnType<typeof phase> | null, latest: string): MrChange['repositories'][number] {
  return {
    name, order, state, root: `/fixture/mr/${name}`, base_commit: order === 0 ? '1880038ce9bf866663d602870d59eb98ed15dab9' : '5076f720345747bcf6ede10cafe82b71d82f9260',
    tree_hash: D(order === 0 ? '1' : '2').slice(0, 40), subject_digest: D(order === 0 ? '3' : '4'), prepared_digest: D(order === 0 ? '5' : '6'),
    prepare: phase('ready_to_apply', `20261126T1155${order}9-prep${order}`), preflight: phase('ready_to_apply', `20261126T1205${order}0-pref${order}`),
    apply, changed_files: files, latest_event: { at: '2026-11-26T13:17:12+00:00', event: latest, repository: name, detail: {} },
  };
}

const LANG_FILES = ['src/main/java/org/apache/commons/lang3/StringUtils.java'];
const TEXT_FILES = ['src/main/java/org/apache/commons/text/StrSubstitutor.java', 'src/main/java/org/apache/commons/text/StringSubstitutor.java',
  'src/main/java/org/apache/commons/text/similarity/EditDistanceFrom.java', 'src/main/java/org/apache/commons/text/similarity/SimilarityScoreFrom.java',
  'src/main/java/org/apache/commons/text/translate/CharSequenceTranslator.java'];
const PROMOTION = { gav: 'org.apache.commons:commons-lang3:3.22.1-SNAPSHOT', files: [
  { name: 'commons-lang3-3.22.1-SNAPSHOT.jar', sha256: 'a4ca47f7ca9e872d79eb73a15b8d67755e8be1d91ca937e8af37ab614082763d' },
  { name: 'commons-lang3-3.22.1-SNAPSHOT.pom', sha256: '8ff27a0ce24edeb4de2d34dbfe1066c76f7f248dc0a6533eecf959c1bcfb702c' }] };
const ev = (at: string, event: string, repositoryName: string | null, detail: Record<string, string> = {}) => ({ at, event, repository: repositoryName, detail });

export function fixtureMrChanges(mode: FixtureMrMode): Record<string, MrChange> {
  if (mode === 'none' || mode === 'unavailable') return {};
  const run9: MrChange = {
    mr_id: RUN9_ID, schema: 'kriya.mr.coordination/1', global_state: 'APPLIED', known_state: true, terminal: true,
    set_approval: { status: 'APPROVED', set_digest: '04445696244fa0952203cbd2908ebdf533a2e65685f12e5902df1ae9cfddb401', reason_code: null },
    repositories: [repository('commons-lang', 0, 'APPLIED', LANG_FILES, phase('applied', '20261126T1316-apply0'), 'apply_member_ended'),
                   repository('commons-text', 1, 'APPLIED', TEXT_FILES, phase('applied', '20261126T1317-apply1'), 'apply_member_ended')],
    promotion: PROMOTION,
    events: [ev('2026-11-26T11:55:39+00:00', 'prepare_started', null), ev('2026-11-26T11:55:39+00:00', 'prepare_started', 'commons-lang'),
             ev('2026-11-26T12:05:30+00:00', 'preflight_started', 'commons-lang'), ev('2026-11-26T12:10:02+00:00', 'ready_to_apply', 'commons-lang'),
             ev('2026-11-26T12:14:40+00:00', 'promoted', 'commons-lang'), ev('2026-11-26T12:14:41+00:00', 'prepare_started', 'commons-text'),
             ev('2026-11-26T12:48:10+00:00', 'preflight_started', 'commons-text'), ev('2026-11-26T12:55:31+00:00', 'ready_to_apply', 'commons-text'),
             ev('2026-11-26T12:55:31+00:00', 'approval_requested', null), ev('2026-11-26T13:15:02+00:00', 'apply_started', null),
             ev('2026-11-26T13:16:20+00:00', 'apply_member_ended', 'commons-lang', { member_state: 'APPLIED' }),
             ev('2026-11-26T13:17:12+00:00', 'apply_member_ended', 'commons-text', { member_state: 'APPLIED' }),
             ev('2026-11-26T13:17:12+00:00', 'apply_ended', null, { global_state: 'APPLIED' })],
    events_total: 13, actions: [],
  };
  if (mode === 'run9') return { [RUN9_ID]: run9 };
  const ready: MrChange = {
    ...run9, mr_id: READY_ID, global_state: 'READY_FOR_APPROVAL', terminal: false,
    set_approval: { status: 'MISSING', set_digest: D('d'), reason_code: 'MR_APPROVAL_MISSING' },
    repositories: run9.repositories.map((r) => ({ ...r, state: 'READY_TO_APPLY', apply: null, latest_event: { ...r.latest_event!, event: 'ready_to_apply' } })),
    events: run9.events.slice(0, 9), events_total: 9,
    actions: [
      { id: 'approve', label: 'Approve the complete repository set', requires_approval: true, command: 'kriya mr approve <repository> <repository> ...', why: 'interactive only: a person reviews every prepared change and types the set digest prefix; nothing is applied' },
      { id: 'apply', label: 'Apply the approved set', requires_approval: true, command: 'kriya mr apply <manifest> --set-digest <set digest>', why: "model-free replay through each repository's own writer, in order; refused unless the exact set is approved" },
    ],
  };
  const recovery: MrChange = {
    ...run9, mr_id: RECOVERY_ID, global_state: 'RECOVERY_REQUIRED', terminal: true,
    repositories: [run9.repositories[0]!, { ...run9.repositories[1]!, state: 'FAILED', apply: phase('failed', '20261126T1400-apply1', ['FINAL_REGRESSION_BLOCKING'], false),
                                             latest_event: ev('2026-11-26T14:01:00+00:00', 'apply_member_ended', 'commons-text', { member_state: 'FAILED', reason_code: 'FINAL_REGRESSION_BLOCKING' }) }],
    events: [...run9.events.slice(0, 11), ev('2026-11-26T14:01:00+00:00', 'apply_member_ended', 'commons-text', { member_state: 'FAILED', reason_code: 'FINAL_REGRESSION_BLOCKING' }),
             ev('2026-11-26T14:01:00+00:00', 'apply_ended', null, { global_state: 'RECOVERY_REQUIRED' })],
    events_total: 13,
    actions: [{ id: 'inspect', label: 'Inspect each repository', requires_approval: false, command: null, why: "some repositories may be applied and others not: Kriya never claims cross-repository atomicity and takes no automatic action; the per-repository states below are the apply journal's" }],
  };
  return { [READY_ID]: ready, [RUN9_ID]: run9, [RECOVERY_ID]: recovery };
}

export function fixtureMrList(mode: FixtureMrMode): MrList {
  if (mode === 'unavailable') return { available: false, unavailable_reason: 'PermissionError: [Errno 13] Permission denied (fixture)', items: [], total: 0, truncated: false };
  const items = Object.values(fixtureMrChanges(mode)).map((c) => ({
    mr_id: c.mr_id, global_state: c.global_state, repositories: c.repositories.map((r) => r.name),
    updated_at: c.events[c.events.length - 1]?.at ?? null, set_digest: c.set_approval.set_digest,
  }));
  return { available: true, unavailable_reason: null, items, total: items.length, truncated: false };
}

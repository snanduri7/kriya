"""MR-2 step E: the non-writing coordinator of a two-repository change (upstream A -> downstream B).

It owns ONLY global sequencing and result truth. It never writes source, never decides a plan and never verifies a repository itself:
every repository runs the existing single-repository workflow (``RepositoryRunner``: an enforce run in ``mr_mode`` prepare / preflight /
apply), the canonical writer applies, and per-repository verification stays with that run. What the coordinator writes is coordination
state only - its global record and the journal entries (kriya/config/mr_approval.py), the promoted artifact store, and B's protected
artifact binding through the persistence owner.

Sequence (``prepare``): A prepare -> A preflight (READY_TO_APPLY) -> A's candidate stays inside its declared write paths -> promote A's
EXACT candidate (the builder builds A's base commit overlaid with the candidate bytes the prepared subject binds; the jar/pom are hashed
into a Kriya-owned store keyed by A's subject; B's binding names exactly those digests) -> B prepare + preflight, consuming that binding
(MR-2 step D) -> the approval request: the complete ordered set. ``apply`` validates the ONE authentic global approval for the complete set
(``begin_set_application``), then applies A, then B, each through its own apply run; an earlier failure stops the sequence; one APPLIED
member followed by a failed one is RECOVERY_REQUIRED (never rolled back). An apply interrupted after the journal said APPLYING is
reconciled from the commit transaction's own evidence journal, never guessed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

from kriya.config import mr_approval
from kriya.control.persistence import load_accepted_candidate, load_prepared_candidate, save_protected_artifact_binding
from kriya.platform.filesystem_semantics import PathRelation, path_relation
from kriya.tools.protected_artifacts import binding_document, load_protected_artifacts, verify_store
from kriya.workflow import mr_prepare, mr_promotion
from kriya.workflow.mr_promotion import MR_PROMOTION_OUTPUT_INVALID
from kriya.workflow.mr_reconcile import commit_outcome_of_run

MANIFEST_SCHEMA = "kriya.mr.manifest/1"
COORDINATION_SCHEMA = "kriya.mr.coordination/1"

MR_MANIFEST_INVALID = "MR_MANIFEST_INVALID"
MR_REPOSITORY_NOT_READY = "MR_REPOSITORY_NOT_READY"           # a repository's prepare/preflight did not reach READY_TO_APPLY
MR_BASE_NOT_DECLARED = "MR_BASE_NOT_DECLARED"                 # a repository was prepared on a base the manifest does not declare
MR_WRITE_SCOPE_EXCEEDED = "MR_WRITE_SCOPE_EXCEEDED"           # a candidate writes outside its repository's declared write paths
MR_PROMOTION_FAILED = "MR_PROMOTION_FAILED"
MR_UPSTREAM_NOT_CONSUMED = "MR_UPSTREAM_NOT_CONSUMED"         # B's prepared record does not bind the promoted artifact
MR_ARTIFACT_SUBSTITUTED = "MR_ARTIFACT_SUBSTITUTED"           # a bound artifact's stored bytes are not the bound bytes (checked before any apply)
MR_BUILDER_CONFIG_REFUSED = "MR_BUILDER_CONFIG_REFUSED"       # the upstream's declared kriya config could not be loaded / was refused (SEC-009)
MR_BUILDER_NOT_PROVIDED = "MR_BUILDER_NOT_PROVIDED"           # a promotion was reached by a coordinator built without a builder (apply never builds)
MR_COORDINATOR_REASON_CODES = frozenset({"MR_RUNNER_NO_RESULT", MR_BUILDER_CONFIG_REFUSED, MR_BUILDER_NOT_PROVIDED, MR_MANIFEST_INVALID, MR_REPOSITORY_NOT_READY, MR_BASE_NOT_DECLARED, MR_WRITE_SCOPE_EXCEEDED,
                                         MR_PROMOTION_FAILED, MR_UPSTREAM_NOT_CONSUMED, MR_ARTIFACT_SUBSTITUTED,
                                         *mr_promotion.PROMOTION_REASON_CODES})   # the contained Maven builder's (kriya/workflow/mr_promotion.py)

# Global states of the change (the journal holds the apply truth; these name where the sequence is).
PREPARING, READY_FOR_APPROVAL, APPLYING, APPLIED, FAILED, RECOVERY_REQUIRED = (
    "PREPARING", "READY_FOR_APPROVAL", "APPLYING", "APPLIED", "FAILED", "RECOVERY_REQUIRED")

_SHA = re.compile(r"[0-9a-f]{40}")


class MRCoordinatorRefused(Exception):
    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True)
class Publication:
    group_id: str
    artifact_id: str
    version: str


@dataclass(frozen=True)
class RepositorySpec:
    name: str
    root: str
    base_commit: str
    write_paths: Tuple[str, ...]
    publishes: Optional[Publication] = None
    depends_on: Optional[str] = None
    config: Optional[str] = None                 # the repository's own kriya config (absolute), for the real runner
    generate_args: Tuple[str, ...] = ()          # operator-declared extra `kriya generate` arguments (e.g. --requirements)


@dataclass(frozen=True)
class Manifest:
    goal: str
    upstream: RepositorySpec
    downstream: RepositorySpec
    mr_id: str          # digest of the canonical manifest: one change, one record

    @property
    def ordered(self) -> Tuple[RepositorySpec, RepositorySpec]:
        return (self.upstream, self.downstream)


class RepositoryRunner(Protocol):
    async def run(self, root: str, goal: str, *, mr_mode: str, mr_set_digest: Optional[str] = None) -> Dict[str, Any]: ...


class ArtifactBuilder(Protocol):
    def build(self, *, root: str, base_commit: str, overlay: Mapping[str, str], publication: Publication, out_dir: str) -> Tuple[str, str]:
        """Build ``root`` at ``base_commit`` with ``overlay`` (path -> exact text) applied, contained; -> (jar path, pom path) inside ``out_dir``.
        A builder MAY expose ``build_inputs`` (a mapping naming what produced the last build); the promotion record carries it."""
        ...


def _refuse(code: str, detail: str) -> MRCoordinatorRefused:
    return MRCoordinatorRefused(code, detail)


def parse_manifest(document: Any) -> Manifest:
    """The operator-declared manifest: exactly two independent repositories, upstream first, each with its base commit and write paths; the
    upstream publishes one GAV and the downstream depends on it."""
    if not isinstance(document, Mapping) or document.get("schema") != MANIFEST_SCHEMA:
        raise _refuse(MR_MANIFEST_INVALID, f"not a {MANIFEST_SCHEMA} document")
    goal, repos = document.get("goal"), document.get("repositories")
    if not isinstance(goal, str) or not goal.strip() or not isinstance(repos, list) or len(repos) != 2:
        raise _refuse(MR_MANIFEST_INVALID, "a manifest names a goal and exactly two repositories (upstream first)")
    specs: List[RepositorySpec] = []
    for entry in repos:
        if not isinstance(entry, Mapping):
            raise _refuse(MR_MANIFEST_INVALID, "a repository entry is not an object")
        name, root, base = entry.get("name"), entry.get("root"), entry.get("base_commit")
        paths = entry.get("write_paths")
        if (not isinstance(name, str) or not name or not isinstance(root, str) or not os.path.isabs(root) or not os.path.isdir(root)
                or not isinstance(base, str) or not _SHA.fullmatch(base) or not isinstance(paths, list) or not paths
                or any(not isinstance(p, str) or not p or os.path.isabs(p) or ".." in p.split("/") for p in paths)):
            raise _refuse(MR_MANIFEST_INVALID, f"repository {name!r}: name, absolute existing root, 40-hex base_commit and relative write_paths")
        pub = entry.get("publishes")
        publication = None
        if pub is not None:
            if not isinstance(pub, Mapping) or not all(isinstance(pub.get(k), str) and pub.get(k) for k in ("group_id", "artifact_id", "version")):
                raise _refuse(MR_MANIFEST_INVALID, f"repository {name!r}: publishes names group_id, artifact_id, version")
            publication = Publication(pub["group_id"], pub["artifact_id"], pub["version"])
        config, extra = entry.get("config"), entry.get("generate_args", [])
        if (config is not None and (not isinstance(config, str) or not os.path.isabs(config))) or not isinstance(extra, list) \
                or any(not isinstance(a, str) for a in extra) or any(a.startswith("--mr-") for a in extra):
            raise _refuse(MR_MANIFEST_INVALID, f"repository {name!r}: config is an absolute path; generate_args are strings (no --mr-* options)")
        specs.append(RepositorySpec(name, os.path.realpath(root), base, tuple(paths), publication, entry.get("depends_on"), config, tuple(extra)))
    upstream, downstream = specs
    if upstream.name == downstream.name or upstream.root == downstream.root:
        raise _refuse(MR_MANIFEST_INVALID, "the two repositories must be distinct")
    for a, b in ((upstream.root, downstream.root), (downstream.root, upstream.root)):
        if path_relation(a, b) is not PathRelation.OUTSIDE:   # inside, or undecidable: never independent
            raise _refuse(MR_MANIFEST_INVALID, f"{b} lies inside {a}: the repositories must be independent")
    if upstream.publishes is None or upstream.depends_on is not None or downstream.depends_on != upstream.name or downstream.publishes is not None:
        raise _refuse(MR_MANIFEST_INVALID, "the upstream publishes one artifact and the downstream depends_on the upstream")
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return Manifest(goal, upstream, downstream, hashlib.sha256(canonical.encode("utf-8")).hexdigest())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _inside(path: str, write_paths: Sequence[str]) -> bool:
    return any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") for p in write_paths)


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class MRCoordinator:
    def __init__(self, manifest: Manifest, runner: RepositoryRunner, builder: Optional[ArtifactBuilder]) -> None:
        self.manifest = manifest
        self.runner = runner
        self.builder = builder

    # ------------------------------------------------------------------ state

    def state(self) -> Dict[str, Any]:
        return mr_approval.load_coordination_state(self.manifest.mr_id) or {
            "schema": COORDINATION_SCHEMA, "mr_id": self.manifest.mr_id, "global_state": PREPARING, "repositories": {}, "events": []}

    def _save(self, state: Dict[str, Any], event: str, **detail: Any) -> Dict[str, Any]:
        state["events"].append({"at": _now(), "event": event, **detail})
        mr_approval.save_coordination_state(self.manifest.mr_id, state)
        return state

    def _fail(self, state: Dict[str, Any], code: str, detail: str) -> MRCoordinatorRefused:
        state["global_state"] = FAILED if state.get("global_state") != RECOVERY_REQUIRED else RECOVERY_REQUIRED
        self._save(state, "refused", reason_code=code, detail=detail)
        return _refuse(code, detail)

    # ------------------------------------------------------------------ prepare

    async def _ready(self, state: Dict[str, Any], spec: RepositorySpec) -> Dict[str, Any]:
        """One repository: its existing workflow to a durable prepared candidate, then the model-free preflight (READY_TO_APPLY)."""
        for mode in (mr_prepare.MR_MODE_PREPARE, mr_prepare.MR_MODE_PREFLIGHT):
            self._save(state, f"{mode}_started", repository=spec.name)
            result = await self.runner.run(spec.root, self.manifest.goal, mr_mode=mode)
            state["repositories"].setdefault(spec.name, {})[f"{mode}_run_id"] = result.get("run_id")
            state["repositories"][spec.name][f"{mode}_result"] = result      # the child's complete structured result, kept as evidence (never re-derived)
            if result.get("status") != "ready_to_apply":
                raise self._fail(state, MR_REPOSITORY_NOT_READY,
                                 f"{spec.name} {mode}: {result.get('status')} {result.get('reason_codes')} {result.get('error') or ''}".strip())
        try:
            record = mr_prepare.load_valid_prepared(spec.root, load_prepared_candidate)
        except mr_prepare.PreparedApplyRefused as refusal:
            raise self._fail(state, MR_REPOSITORY_NOT_READY, f"{spec.name}: {refusal}") from refusal
        if record["base_commit"] != spec.base_commit:
            raise self._fail(state, MR_BASE_NOT_DECLARED, f"{spec.name} was prepared on {record['base_commit']}, the manifest declares {spec.base_commit}")
        snapshot = load_accepted_candidate(spec.root) or {}
        outside = [path for path in mr_prepare.candidate_paths(snapshot) if not _inside(path, spec.write_paths)]
        if outside:
            raise self._fail(state, MR_WRITE_SCOPE_EXCEEDED, f"{spec.name} writes outside its declared write paths: {outside}")
        member = mr_prepare.member_of_record(record)
        state["repositories"][spec.name].update({"state": mr_prepare.READY_TO_APPLY, "member": member})
        self._save(state, "ready_to_apply", repository=spec.name, subject_digest=member["subject_digest"])
        return record

    def _promote(self, state: Dict[str, Any], upstream_record: Mapping[str, Any]) -> Dict[str, Any]:
        """A's EXACT candidate as the downstream's protected artifact: built from A's declared base + the candidate bytes, stored by content."""
        spec, publication = self.manifest.upstream, self.manifest.upstream.publishes
        assert publication is not None
        try:      # exactly the bytes the validated prepared record binds, re-bound unit by unit (never the snapshot as it merely is)
            overlay = mr_prepare.candidate_overlay(load_accepted_candidate(spec.root) or {}, upstream_record, spec.root)
        except mr_prepare.PreparedApplyRefused as refusal:
            raise self._fail(state, MR_PROMOTION_FAILED, f"{spec.name}: {refusal}") from refusal
        overlay_digest = hashlib.sha256(json.dumps(overlay, sort_keys=True).encode("utf-8")).hexdigest()
        store = os.path.join(mr_approval.store_directory(), "artifacts", upstream_record["subject_digest"],
                             f"{publication.group_id}.{publication.artifact_id}.{publication.version}")
        jar_name, pom_name = f"{publication.artifact_id}-{publication.version}.jar", f"{publication.artifact_id}-{publication.version}.pom"
        if self.builder is None:
            raise self._fail(state, MR_BUILDER_NOT_PROVIDED, "this coordinator was built without a promotion builder")
        try:
            with tempfile.TemporaryDirectory(prefix="kriya-mr-build-") as out_dir:
                jar, pom = self.builder.build(root=spec.root, base_commit=spec.base_commit, overlay=overlay, publication=publication, out_dir=out_dir)
                for produced in (jar, pom):
                    real = os.path.realpath(produced)
                    if path_relation(out_dir, real) is not PathRelation.WITHIN or os.path.islink(produced) or not os.path.isfile(real):
                        raise _refuse(MR_PROMOTION_OUTPUT_INVALID, f"the builder returned {produced!r}, not a regular file inside its output directory")
                if os.path.isdir(store):
                    shutil.rmtree(store)      # an earlier promotion of the same subject is rebuilt, never trusted
                os.makedirs(store, mode=0o700)
                shutil.copyfile(jar, os.path.join(store, jar_name))
                shutil.copyfile(pom, os.path.join(store, pom_name))
        except (MRCoordinatorRefused, mr_promotion.PromotionBuildRefused) as refusal:   # a typed builder refusal is the change's recorded failure
            raise self._fail(state, refusal.reason_code, refusal.detail) from refusal
        except Exception as error:
            raise self._fail(state, MR_PROMOTION_FAILED, f"{type(error).__name__}: {error}") from error
        entry = {"group_id": publication.group_id, "artifact_id": publication.artifact_id, "version": publication.version, "store": store,
                 "files": {jar_name: _sha256_file(os.path.join(store, jar_name)), pom_name: _sha256_file(os.path.join(store, pom_name))}}
        document = binding_document([entry])
        save_protected_artifact_binding(self.manifest.downstream.root, document)
        for artifact in load_protected_artifacts(self.manifest.downstream.root):
            verify_store(artifact)
        promotion = {"source": {"repository": spec.name, "root": spec.root, "base_commit": spec.base_commit,
                                "subject_digest": upstream_record["subject_digest"], "overlay_digest": overlay_digest},
                     "artifact": entry, "build": dict(getattr(self.builder, "build_inputs", None) or {})}
        state["promotion"] = promotion
        self._save(state, "promoted", gav=f"{publication.group_id}:{publication.artifact_id}:{publication.version}", files=entry["files"])
        return promotion

    async def prepare(self) -> Dict[str, Any]:
        """A to READY, promotion, B to READY consuming A's artifact -> the approval request for the complete ordered set."""
        state = self.state()
        state["global_state"] = PREPARING
        self._save(state, "prepare_started", goal_digest=hashlib.sha256(self.manifest.goal.encode("utf-8")).hexdigest())
        upstream = await self._ready(state, self.manifest.upstream)
        promotion = self._promote(state, upstream)
        downstream = await self._ready(state, self.manifest.downstream)
        expected = mr_prepare.upstream_artifact_identity(self.manifest.downstream.root)
        if downstream["upstream_artifacts"] is None or downstream["upstream_artifacts"] != expected:
            raise self._fail(state, MR_UPSTREAM_NOT_CONSUMED, f"{self.manifest.downstream.name} did not verify against the promoted artifact")
        members = [state["repositories"][spec.name]["member"] for spec in self.manifest.ordered]
        state.update({"global_state": READY_FOR_APPROVAL, "set_digest": mr_approval.set_digest_of(members)})
        self._save(state, "approval_requested", set_digest=state["set_digest"], promotion=promotion["artifact"]["files"])
        return state

    # ------------------------------------------------------------------ apply

    def _reconcile_in_doubt(self, state: Dict[str, Any], set_digest: str) -> None:
        """A member left APPLYING (its apply run's report was lost) is settled from the commit evidence of the run the coordinator recorded."""
        journal = mr_approval.load_journal(set_digest)
        for entry in (journal or {}).get("members", ()):
            if entry["state"] != mr_approval.APPLYING:
                continue
            spec = next(spec for spec in self.manifest.ordered if spec.root == entry["root"])
            run_id = entry.get("apply_run_id")      # recorded by the apply run itself when it was authorized
            outcome = commit_outcome_of_run(spec.root, run_id) if run_id else mr_approval.RECOVERY_REQUIRED
            mr_approval.record_member_outcome(set_digest, root=spec.root, state=outcome, detail="reconciled from the commit evidence journal")
            state["repositories"][spec.name]["state"] = outcome
            self._save(state, "apply_reconciled", repository=spec.name, run_id=run_id, outcome=outcome)

    def _current_members(self, state: Dict[str, Any], set_digest: str) -> List[Dict[str, Any]]:
        journal = mr_approval.load_journal(set_digest)
        applied = {e["root"] for e in (journal or {}).get("members", ()) if e["state"] == mr_approval.APPLIED}
        return [{"root": spec.root} if spec.root in applied else mr_prepare.prepared_member(spec.root, load_prepared_candidate)
                for spec in self.manifest.ordered]

    async def apply(self, set_digest: str) -> Dict[str, Any]:
        state = self.state()
        self._reconcile_in_doubt(state, set_digest)
        for spec in self.manifest.ordered:      # every bound artifact is still exactly what was promoted, BEFORE any member is applied
            try:
                for artifact in load_protected_artifacts(spec.root):
                    verify_store(artifact)
            except Exception as error:
                raise self._fail(state, MR_ARTIFACT_SUBSTITUTED, f"{spec.name}: {error}") from error
        try:
            mr_approval.begin_set_application(set_digest, self._current_members(state, set_digest))
        except (mr_approval.MRApprovalRefused, mr_prepare.PreparedApplyRefused) as refusal:
            journal = mr_approval.load_journal(set_digest)
            if journal is not None and journal.get("global_state") in (mr_approval.FAILED, mr_approval.RECOVERY_REQUIRED):
                state["global_state"] = journal["global_state"]
            self._save(state, "apply_refused", reason_code=refusal.reason_code, detail=refusal.detail)
            raise
        state["global_state"] = APPLYING
        self._save(state, "apply_started", set_digest=set_digest)
        for spec in self.manifest.ordered:
            journal = mr_approval.load_journal(set_digest)
            entry = next(e for e in journal["members"] if e["root"] == spec.root)
            if entry["state"] == mr_approval.APPLIED:
                continue
            self._save(state, "apply_member_started", repository=spec.name)
            result = await self.runner.run(spec.root, self.manifest.goal, mr_mode=mr_prepare.MR_MODE_APPLY, mr_set_digest=set_digest)
            state["repositories"].setdefault(spec.name, {})["apply_run_id"] = result.get("run_id")
            state["repositories"][spec.name]["apply_result_full"] = result   # the child's complete structured result, kept as evidence
            journal = mr_approval.load_journal(set_digest)
            entry = next(e for e in journal["members"] if e["root"] == spec.root)
            if entry["state"] == mr_approval.APPLYING:      # the run ended without recording its outcome: settle it from the commit evidence
                self._reconcile_in_doubt(state, set_digest)
                journal = mr_approval.load_journal(set_digest)
                entry = next(e for e in journal["members"] if e["root"] == spec.root)
            state["repositories"][spec.name].update({"state": entry["state"], "apply_result": {
                "status": result.get("status"), "reason_codes": result.get("reason_codes"), "mr_apply": result.get("mr_apply")}})
            self._save(state, "apply_member_ended", repository=spec.name, member_state=entry["state"])
            if entry["state"] != mr_approval.APPLIED:
                break
        journal = mr_approval.load_journal(set_digest)
        global_state = journal["global_state"] if journal else RECOVERY_REQUIRED
        if global_state not in (APPLIED, RECOVERY_REQUIRED):
            # nothing applied and a member failed: FAILED; never success unless EVERY member is APPLIED
            global_state = RECOVERY_REQUIRED if any(e["state"] == mr_approval.APPLIED for e in journal["members"]) else FAILED
        state["global_state"] = global_state
        self._save(state, "apply_ended", global_state=global_state)
        return state


# ----------------------------------------------------------------------------- the real runner (the operator's own `kriya generate` per repository)


def _last_json_object(text: str) -> Optional[Dict[str, Any]]:
    """The JSON result `kriya generate --json` prints last (indented); None when there is none."""
    decoder = json.JSONDecoder()
    for start in sorted((m.start() for m in re.finditer(r"(?m)^\{", text)), reverse=True):
        try:
            value, _end = decoder.raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


class CliRepositoryRunner:
    """Each repository's part is exactly `kriya [--config C] generate --mr-mode M [--mr-set-digest D] [--mr-write-path P ...] --json [args] GOAL` run IN that repository:
    the same composition (configuration, run context, launch preflight) an operator's own run has. Spawned through the fail-closed process
    owner (kriya/tools/process.py)."""

    def __init__(self, kriya_executable: str, *, configs: Optional[Mapping[str, Optional[str]]] = None,
                 extra_args: Optional[Mapping[str, Sequence[str]]] = None, write_paths: Optional[Mapping[str, Sequence[str]]] = None) -> None:
        self.kriya_executable = kriya_executable
        self.configs = dict(configs or {})
        self.extra_args = {root: tuple(args) for root, args in (extra_args or {}).items()}
        self.write_paths = {root: tuple(paths) for root, paths in (write_paths or {}).items()}   # the manifest's operator write scope, every mode

    async def run(self, root: str, goal: str, *, mr_mode: str, mr_set_digest: Optional[str] = None) -> Dict[str, Any]:
        import asyncio

        from kriya.tools.process import spawn_subprocess_exec_fail_closed
        config = self.configs.get(root)
        argv = [self.kriya_executable, *(("--config", config) if config else ()), "generate", "--mr-mode", mr_mode,
                *(("--mr-set-digest", mr_set_digest) if mr_set_digest else ()),
                *(arg for path in self.write_paths.get(root, ()) for arg in ("--mr-write-path", path)),
                "--json", *self.extra_args.get(root, ()), goal]
        process = await spawn_subprocess_exec_fail_closed(*argv, cwd=root, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                          stderr=asyncio.subprocess.PIPE)
        stdout, stderr = await process.communicate()
        result = _last_json_object(stdout.decode("utf-8", "replace"))
        if result is None:
            return {"status": "runner_error", "reason_codes": ["MR_RUNNER_NO_RESULT"], "returncode": process.returncode,
                    "error": stderr.decode("utf-8", "replace")[-2000:]}
        return result


def load_manifest(path: str) -> Manifest:
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as error:
        raise _refuse(MR_MANIFEST_INVALID, f"{path}: {error}") from error
    return parse_manifest(document)


def contained_builder_for(spec: RepositorySpec) -> ArtifactBuilder:
    """The real promotion builder for the upstream ``spec``: the contained Maven builder over validators built from EXACTLY the configuration the
    upstream's own run uses (its containment/R3 policy) - resolved by the configuration owner for the upstream ROOT as a run started there
    resolves it (``ConfigService.resolve``: that folder's approval store, the manifest's ``config`` exactly as the child's ``--config``, else the
    folder's own kriya.yaml), never against the coordinator's working directory. MEASURED (2026-11-25): an operator approval of a workspace's
    configuration is honoured only for a resolution standing in that workspace; a plain ``load_config(path)`` from elsewhere refused it.
    A configuration that cannot be loaded or is refused is the typed MR_BUILDER_CONFIG_REFUSED."""
    from kriya.config.service import ConfigService
    from kriya.context.model import RequestContext
    from kriya.tools.validate import PolymorphicValidator

    resolved = ConfigService().resolve(RequestContext.local(spec.root), config_path=spec.config)
    if resolved.app is None:
        failure = resolved.failure or {}
        raise _refuse(MR_BUILDER_CONFIG_REFUSED, f"repository {spec.name!r} ({spec.config or 'its kriya.yaml'}): {failure.get('code')}: {failure.get('message')}")
    autonomy = resolved.app.autonomy

    def validator_factory(export: str) -> Any:
        return PolymorphicValidator(export, original_workspace_path=spec.root, autonomy_cfg=autonomy)

    return mr_promotion.ContainedMavenBuilder(validator_factory)


def _real_coordinator(manifest_path: str, builder: Optional[ArtifactBuilder] = None, *, promotes: bool) -> MRCoordinator:
    """``promotes``: only prepare builds the upstream artifact, so only prepare loads the upstream config and constructs the builder; apply never
    touches either (it consumes the promotion recorded at prepare time)."""
    import sys

    manifest = load_manifest(manifest_path)
    executable = os.path.join(os.path.dirname(sys.executable), "kriya")
    runner = CliRepositoryRunner(executable, configs={spec.root: spec.config for spec in manifest.ordered},
                                 extra_args={spec.root: spec.generate_args for spec in manifest.ordered},
                                 write_paths={spec.root: spec.write_paths for spec in manifest.ordered})
    if builder is None and promotes:
        builder = contained_builder_for(manifest.upstream)
    return MRCoordinator(manifest, runner, builder)


def run_prepare(manifest_path: str, builder: Optional[ArtifactBuilder] = None) -> Dict[str, Any]:
    import asyncio

    coordinator = _real_coordinator(manifest_path, builder, promotes=True)
    return asyncio.run(coordinator.prepare())


def run_apply(manifest_path: str, set_digest: str) -> Dict[str, Any]:
    import asyncio

    try:
        return asyncio.run(_real_coordinator(manifest_path, promotes=False).apply(set_digest))
    except (mr_approval.MRApprovalRefused, mr_prepare.PreparedApplyRefused) as refusal:
        raise _refuse(refusal.reason_code, refusal.detail) from refusal

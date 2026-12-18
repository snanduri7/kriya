"""MR-2 steps E/F: the non-writing coordinator of a two-repository change (kriya/application/mr_coordinator.py), proven end to end.

Each repository runs the REAL WorkflowController enforce path (tests/_enforce_unit_harness.py: model transport and toolchain gates scripted) in
prepare / preflight / apply. The builder is deterministic: its "jar" is the exact overlay it was handed. B's scripted test gate reads the artifact
bound for its contained build (MR-2 step D's binding) and passes ONLY when that artifact carries A's candidate bytes - the integrated proof that B
was verified against A's exact candidate (the container-level read-only consumption itself was MEASURED in step D).
"""
import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import pytest
from _enforce_unit_harness import PASSING, run_enforce

from kriya.application import mr_coordinator as mc
from kriya.config import mr_approval
from kriya.workflow.mr_promotion import MR_PROMOTION_GAV_MISMATCH, MR_PROMOTION_OUTPUT_INVALID, PromotionBuildRefused
from kriya.workflow.plan_schema import EngineeringPlan

GOAL = "Add helper() to liba and use it from libb"
A_FILE, B_FILE = "liba/helper.py", "libb/use.py"
A_SOURCE = "def helper():\n    return 'from-a-candidate'\n"
B_SOURCE = "from liba.helper import helper\n\ndef use():\n    return helper()\n"
FAILING = {"success": False, "output": "libb/test_use.py F\nE   AssertionError\n1 failed in 0.01s"}



def _bound_liba_jar(profile) -> str:
    """The text of the liba JAR B's contained build would resolve: the READ-ONLY mount at its exact file path in the GAV directory
    (MAVEN-PACKAGE-PROTECTED-GAV-001: one mount per bound file); "" when the profile binds none."""
    from kriya.tools.containment_oci import MAVEN_CACHE_MOUNT

    target = f"{MAVEN_CACHE_MOUNT}/org/example/liba/1.0-SNAPSHOT/liba-1.0-SNAPSHOT.jar"
    mounts = [m for m in profile.additional_mounts if m.container_path == target and not m.writable]
    return Path(mounts[0].host_path).read_text() if mounts else ""

def _plan(path: str) -> EngineeringPlan:
    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [{"id": "s1", "description": f"write {path}", "execution_method": "model", "planned_files": [{"path": path, "action": "create"}],
                      "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}]}]})


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _repo(root: Path, package: str) -> Tuple[Path, str]:
    root.mkdir(parents=True)
    (root / package).mkdir()
    (root / package / "__init__.py").write_text("")
    (root / "README.md").write_text("base\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root, _git(root, "rev-parse", "HEAD")


class Builder:
    def __init__(self) -> None:
        self.builds = []

    def build(self, *, root: str, base_commit: str, overlay: Mapping[str, str], publication: Any, out_dir: str) -> Tuple[str, str]:
        self.builds.append((root, base_commit, dict(overlay)))
        jar, pom = os.path.join(out_dir, "a.jar"), os.path.join(out_dir, "a.pom")
        Path(jar).write_text(json.dumps(dict(overlay), sort_keys=True))
        Path(pom).write_text(f"<project>{publication.group_id}:{publication.artifact_id}:{publication.version}</project>")
        return jar, pom


class Runner:
    """Each repository's existing workflow (the real controller), run off the coordinator's event loop."""

    def __init__(self, tmp: Path, roots: Dict[str, Path]) -> None:
        self.tmp, self.roots = tmp, roots
        self.b_tests: Any = None          # override B's test gate (a failure injection)
        self.b_saw_a: list = []
        self.on_apply: Dict[str, Any] = {}
        self.calls: list = []

    def _b_tests(self, validator: Any) -> Dict[str, Any]:
        if self.b_tests is not None:
            return self.b_tests(validator)
        # What B's contained build would actually see: the protected mount the GATE's own validator puts into its containment profile
        # (its tree is the run's plan worktree / attempt worktree, inside the real run context) - never the binding read from B's root
        # (MR-2 run 6: that shortcut hid that the gates of a plan worktree mounted nothing).

        with validator.dependency_cache_scope():
            cache = validator._maven_cache_dir()  # pylint: disable=protected-access
            profile, _backend = validator.build_containment_profile_and_backend(dependency_cache_path=cache, dependency_cache_writable=True)
        jar = _bound_liba_jar(profile)
        self.b_saw_a.append("from-a-candidate" in jar)
        return PASSING if "from-a-candidate" in jar else FAILING

    async def run(self, root: str, goal: str, *, mr_mode: str, mr_set_digest: Optional[str] = None) -> Dict[str, Any]:
        name = "a" if Path(root) == self.roots["a"].resolve() else "b"
        self.calls.append((name, mr_mode))
        hook = self.on_apply.get(name) if mr_mode == "apply" else None
        if hook is not None and hook.get("before"):
            return hook["before"]()
        path, source = (A_FILE, A_SOURCE) if name == "a" else (B_FILE, B_SOURCE)
        # every mode gets the manifest's operator write scope, exactly as CliRepositoryRunner hands it (--mr-write-path -> mr_write_paths)
        kwargs = {"mr_mode": mr_mode, **({"mr_set_digest": mr_set_digest} if mr_set_digest else {}), "mr_write_paths": ["liba" if name == "a" else "libb"]}
        run = await asyncio.to_thread(
            run_enforce, self.tmp / name, plan=_plan(path), goal=goal, mode="guardrails", units={"s1": (path, source)},
            existing_workspace=self.roots[name], execute_kwargs=kwargs,
            on_tests=None if name == "a" else self._b_tests)
        if hook is not None and hook.get("after"):
            hook["after"]()
        return run.result.legacy_result


@pytest.fixture
def change(tmp_path):
    a_root, a_base = _repo(tmp_path / "repos" / "liba", "liba")
    b_root, b_base = _repo(tmp_path / "repos" / "libb", "libb")
    manifest = mc.parse_manifest({
        "schema": mc.MANIFEST_SCHEMA, "goal": GOAL, "repositories": [
            {"name": "liba", "root": str(a_root), "base_commit": a_base, "write_paths": ["liba"],
             "publishes": {"group_id": "org.example", "artifact_id": "liba", "version": "1.0-SNAPSHOT"}},
            {"name": "libb", "root": str(b_root), "base_commit": b_base, "write_paths": ["libb"], "depends_on": "liba"}]})
    runner, builder = Runner(tmp_path, {"a": a_root, "b": b_root}), Builder()
    return mc.MRCoordinator(manifest, runner, builder), runner, builder, a_root, b_root


def _clean(root: Path) -> bool:
    return [line for line in _git(root, "status", "--porcelain", "--untracked-files=all").splitlines() if ".kriya/" not in line] == []


def _approve(state: Dict[str, Any], coordinator: mc.MRCoordinator) -> str:
    members = [state["repositories"][spec.name]["member"] for spec in coordinator.manifest.ordered]
    return mr_approval.grant_set_approval(members)      # what `kriya mr approve` records after the person's typed confirmation


def test_b_is_verified_against_a_exact_candidate_and_one_approval_applies_both_in_order(change):
    coordinator, runner, builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    assert state["global_state"] == mc.READY_FOR_APPROVAL, state["events"][-1]
    # promotion built A's declared base overlaid with EXACTLY A's candidate bytes; B's gate saw them through its binding
    assert builder.builds == [(str(a_root.resolve()), coordinator.manifest.upstream.base_commit, {A_FILE: A_SOURCE})]
    assert runner.b_saw_a and all(runner.b_saw_a)
    assert state["promotion"]["source"]["subject_digest"] == state["repositories"]["liba"]["member"]["subject_digest"]
    # preparing wrote nothing to either repository's sources (and nothing of one repository into the other)
    assert _clean(a_root) and _clean(b_root) and not (b_root / A_FILE).exists() and not (a_root / B_FILE).exists()
    digest = _approve(state, coordinator)
    assert digest == state["set_digest"]
    final = asyncio.run(coordinator.apply(digest))
    assert final["global_state"] == mc.APPLIED, final["events"][-3:]
    assert (a_root / A_FILE).read_text() == A_SOURCE and (b_root / B_FILE).read_text() == B_SOURCE
    assert not (a_root / B_FILE).exists() and not (b_root / A_FILE).exists(), "no cross-repository write"
    assert [call for call in runner.calls if call[1] == "apply"] == [("a", "apply"), ("b", "apply")]


def test_b_failing_before_any_apply_leaves_a_unapplied(change):
    coordinator, runner, _builder, a_root, _b_root = change
    runner.b_tests = lambda _validator: FAILING
    with pytest.raises(mc.MRCoordinatorRefused) as refused:
        asyncio.run(coordinator.prepare())
    assert refused.value.reason_code == mc.MR_REPOSITORY_NOT_READY
    assert coordinator.state()["global_state"] == mc.FAILED and not (a_root / A_FILE).exists()


def test_a_substituted_artifact_is_refused_before_any_repository_is_applied(change):
    coordinator, _runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)
    store = Path(state["promotion"]["artifact"]["store"])
    (store / "liba-1.0-SNAPSHOT.jar").write_text(json.dumps({A_FILE: "def helper():\n    return 'substituted'\n"}))
    with pytest.raises(mc.MRCoordinatorRefused) as refused:
        asyncio.run(coordinator.apply(digest))
    assert refused.value.reason_code == mc.MR_ARTIFACT_SUBSTITUTED
    assert not (a_root / A_FILE).exists() and not (b_root / B_FILE).exists()


def test_a_stale_approval_is_refused_before_any_repository_is_applied(change):
    coordinator, runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)
    (b_root / "README.md").write_text("b moved after approval\n")
    _git(b_root, "commit", "-qam", "drift")
    asyncio.run(runner.run(str(b_root), GOAL, mr_mode="prepare"))
    asyncio.run(runner.run(str(b_root), GOAL, mr_mode="preflight"))
    with pytest.raises(mr_approval.MRApprovalRefused) as refused:
        asyncio.run(coordinator.apply(digest))
    assert refused.value.reason_code == mr_approval.MR_APPROVAL_SET_MISMATCH
    assert not (a_root / A_FILE).exists() and not (b_root / B_FILE).exists()


def test_a_applied_then_b_failed_is_recovery_required(change):
    coordinator, runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)
    runner.b_tests = lambda _validator: FAILING           # B's fresh apply-time gates now fail
    final = asyncio.run(coordinator.apply(digest))
    assert final["global_state"] == mc.RECOVERY_REQUIRED
    assert final["repositories"]["liba"]["state"] == "APPLIED" and final["repositories"]["libb"]["state"] == "FAILED"
    assert (a_root / A_FILE).read_text() == A_SOURCE and not (b_root / B_FILE).exists(), "A is kept, nothing is rolled back"


def test_an_apply_interrupted_after_its_commit_is_reconciled_applied_from_the_commit_evidence(change):
    coordinator, runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)

    def lose_the_report() -> None:      # the process died after the canonical commit, before its outcome reached the journal
        path = Path(mr_approval.store_directory()) / f"{digest}.journal.json"
        journal = json.loads(path.read_text())
        journal["members"][0]["state"], journal["global_state"] = "APPLYING", "APPLYING"
        path.write_text(json.dumps(journal))
    runner.on_apply["a"] = {"after": lose_the_report}
    final = asyncio.run(coordinator.apply(digest))
    assert final["global_state"] == mc.APPLIED, final["events"][-4:]
    assert any(e["event"] == "apply_reconciled" and e["outcome"] == "APPLIED" for e in final["events"])
    assert (a_root / A_FILE).read_text() == A_SOURCE and (b_root / B_FILE).read_text() == B_SOURCE


def test_an_apply_interrupted_before_its_commit_is_reconciled_unchanged_and_nothing_follows(change):
    coordinator, runner, _builder, a_root, b_root = change
    state = asyncio.run(coordinator.prepare())
    digest = _approve(state, coordinator)

    def died_after_authorization() -> Dict[str, Any]:       # authorized (APPLYING), then the process died before the commit began
        record = mr_approval.load_set_approval(digest)["set"]["members"][0]
        mr_approval.authorize_member_apply(digest, member=record, run_id="died-before-commit")
        raise_after = {"status": "interrupted"}
        return raise_after
    runner.on_apply["a"] = {"before": died_after_authorization}
    final = asyncio.run(coordinator.apply(digest))
    assert final["repositories"]["liba"]["state"] == "FAILED" and final["global_state"] == mc.FAILED
    assert not (a_root / A_FILE).exists() and not (b_root / B_FILE).exists()
    assert ("b", "apply") not in runner.calls, "a failed upstream stops the sequence"


# ----------------------------------------------------------------------------------------------------------- the live path's seams


def test_an_mr_run_through_the_cli_dispatcher_is_refused_off_the_enforce_path_and_never_reaches_the_direct_pipeline(tmp_path):
    from _strict_doubles import strict_config, strict_engine

    from kriya.cli import _dispatch_generation
    cfg = strict_config()
    assert cfg.workflow_controller.enabled is False
    engine = strict_engine(cfg)
    result = asyncio.run(_dispatch_generation(engine, cfg, goal=GOAL, workspace_path=str(tmp_path), mr_mode="prepare"))
    assert result["status"] == "mr_refused" and result["reason_codes"] == ["MR_MODE_REQUIRES_ENFORCE"]
    assert not engine.run_generation_workflow.called


def test_the_real_runner_runs_exactly_the_operators_generate_in_the_repository_and_reads_its_json_result(tmp_path):
    fake = tmp_path / "kriya"
    fake.write_text("#!/usr/bin/env python3\nimport json, os, sys\nprint('log noise {not json')\n"
                    "print(json.dumps({'status': 'ready_to_apply', 'argv': sys.argv[1:], 'cwd': os.getcwd()}, indent=2))\n")
    fake.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = mc.CliRepositoryRunner(str(fake), configs={str(repo): "/etc/kriya-a.yaml"}, extra_args={str(repo): ["--requirements", "/r.json"]})
    result = asyncio.run(runner.run(str(repo), GOAL, mr_mode="apply", mr_set_digest="d" * 64))
    assert result["status"] == "ready_to_apply" and os.path.realpath(result["cwd"]) == os.path.realpath(repo)
    assert result["argv"] == ["--config", "/etc/kriya-a.yaml", "generate", "--mr-mode", "apply", "--mr-set-digest", "d" * 64, "--json",
                              "--requirements", "/r.json", GOAL]
    silent = tmp_path / "silent"
    silent.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('boom')\nsys.exit(3)\n")
    silent.chmod(0o755)
    failed = asyncio.run(mc.CliRepositoryRunner(str(silent)).run(str(repo), GOAL, mr_mode="prepare"))
    assert failed["status"] == "runner_error" and failed["reason_codes"] == ["MR_RUNNER_NO_RESULT"] and "boom" in failed["error"]


# ----------------------------------------------------------------------------- the contained Maven promotion builder (kriya/workflow/mr_promotion.py)
# Hermetic: the real export / overlay / GAV / output checks around a scripted `_run_maven_cmd` (the contained build itself is the owner's pinned
# Docker run). The scripted Maven packages what is really in the export, so a jar that carries the candidate proves the overlay was built.

POM = ("<project xmlns=\"http://maven.apache.org/POM/4.0.0\"><modelVersion>4.0.0</modelVersion>"
       "<parent><groupId>org.example</groupId><artifactId>parent</artifactId><version>7</version></parent>"
       "<artifactId>liba</artifactId><version>1.0-SNAPSHOT</version></project>\n")
JAVA, JAVA_CANDIDATE = "src/main/java/A.java", "class A { int candidate() { return 1; } }\n"


class ScriptedMavenValidator:
    """The validator surface the builder uses; ``package`` writes target/liba-1.0-SNAPSHOT.jar from the export (``forge`` substitutes part of it)."""

    stack, toolchain_identity = "java", None

    def __init__(self, root: str, forge: Optional[str] = None, forbid: bool = False) -> None:
        self.root, self.forge, self.forbid, self.calls = root, forge, forbid, []

    def dependency_cache_scope(self):
        import contextlib
        return contextlib.nullcontext()

    def _run_maven_cmd(self, goals, cwd, timeout, workspace_path):
        import zipfile
        assert not self.forbid, "nothing may be launched"
        self.calls.append((list(goals), cwd, workspace_path))
        os.makedirs(os.path.join(cwd, "target"))
        with open(os.path.join(cwd, "pom.xml"), "rb") as handle:
            pom = handle.read()
        version = "2.0" if self.forge == "descriptor" else "1.0-SNAPSHOT"
        with zipfile.ZipFile(os.path.join(cwd, "target", "liba-1.0-SNAPSHOT.jar"), "w") as jar:
            jar.writestr("META-INF/maven/org.example/liba/pom.properties", f"artifactId=liba\ngroupId=org.example\nversion={version}\n")
            jar.writestr("META-INF/maven/org.example/liba/pom.xml", pom + (b"<!-- other -->" if self.forge == "pom" else b""))
            jar.writestr("A.java", Path(cwd, JAVA).read_text())
        return {"returncode": 0, "target_started": True, "toolchain_identity": {"containment_image": "maven:x", "image_digest": "sha256:attested"},
                "acquisition_evidence": {"argv": ["mvn", "package", "-DskipTests"], "returncode": 0}}


@pytest.fixture
def maven_upstream(tmp_path):
    root = tmp_path / "liba"
    (root / "src/main/java").mkdir(parents=True)
    (root / "pom.xml").write_text(POM)
    (root / JAVA).write_text("class A {}\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return str(root.resolve()), _git(root, "rev-parse", "HEAD")


def _maven_build(root: str, base: str, out: Path, publication: mc.Publication, **validator: Any):
    from kriya.workflow.mr_promotion import ContainedMavenBuilder
    made = []

    def validator_factory(export: str) -> ScriptedMavenValidator:
        made.append(ScriptedMavenValidator(export, **validator))
        return made[-1]

    out.mkdir()
    builder = ContainedMavenBuilder(validator_factory)
    return builder, made, lambda: builder.build(root=root, base_commit=base, overlay={JAVA: JAVA_CANDIDATE}, publication=publication, out_dir=str(out))


def test_the_builder_refuses_a_gav_the_project_pom_does_not_declare_before_anything_is_launched(maven_upstream, tmp_path):
    root, base = maven_upstream
    _builder, made, build = _maven_build(root, base, tmp_path / "out", mc.Publication("org.example", "liba", "9.9"), forbid=True)
    with pytest.raises(PromotionBuildRefused) as refused:
        build()
    assert refused.value.reason_code == MR_PROMOTION_GAV_MISMATCH and "org.example:liba:1.0-SNAPSHOT" in refused.value.detail   # groupId inherited from <parent>
    assert made and made[0].calls == [] and os.listdir(tmp_path / "out") == []


@pytest.mark.parametrize("forge", [None, "descriptor", "pom"])
def test_the_builder_returns_exactly_the_candidate_build_and_refuses_a_substituted_jar(maven_upstream, tmp_path, forge):
    import zipfile
    root, base = maven_upstream
    builder, made, build = _maven_build(root, base, tmp_path / "out", mc.Publication("org.example", "liba", "1.0-SNAPSHOT"), forge=forge)
    if forge is not None:
        with pytest.raises(PromotionBuildRefused) as refused:
            build()
        assert refused.value.reason_code == MR_PROMOTION_OUTPUT_INVALID and builder.build_inputs is None
        return
    jar, pom = build()
    assert made[0].calls == [(["package", "-DskipTests"], made[0].root, made[0].root)]
    with zipfile.ZipFile(jar) as archive:
        assert archive.read("A.java").decode() == JAVA_CANDIDATE, "the jar was built from base + the candidate overlay"
    assert Path(pom).read_text() == POM and os.path.dirname(jar) == str(tmp_path / "out")
    assert builder.build_inputs["base_commit"] == base and "never verification evidence" in builder.build_inputs["purpose"]
    # the promotion records what the contained run attested and its acquisition phase - not the validator's declaration in their place
    assert builder.build_inputs["execution_evidence"]["toolchain_identity"]["image_digest"] == "sha256:attested"
    assert builder.build_inputs["acquisition_evidence"] == {"argv": ["mvn", "package", "-DskipTests"], "returncode": 0}
    assert not os.path.exists(made[0].root), "the export is removed after the build"
    assert (Path(root) / JAVA).read_text() == "class A {}\n", "the upstream checkout is never written"


def test_promotion_refuses_candidate_bytes_the_prepared_record_does_not_bind(change, monkeypatch):
    coordinator, _runner, builder, _a_root, _b_root = change
    real = mc.load_accepted_candidate

    def tampered(root: str):
        document = real(root)
        for entry in (document or {}).get("units", {}).values():
            for item in entry["files"]:
                item["content"] += "# not the prepared bytes\n"
        return document

    monkeypatch.setattr(mc, "load_accepted_candidate", tampered)
    with pytest.raises(mc.MRCoordinatorRefused) as refused:
        asyncio.run(coordinator.prepare())
    assert refused.value.reason_code == mc.MR_PROMOTION_FAILED and "PREPARED_CANDIDATE_NOT_REPRODUCIBLE" in refused.value.detail
    assert builder.builds == [] and coordinator.state()["global_state"] == mc.FAILED


def test_only_prepare_loads_the_upstream_config_and_a_refused_config_is_a_typed_refusal(tmp_path, monkeypatch):
    """`kriya mr apply` consumes the promotion recorded at prepare time: it never loads the upstream config nor builds a builder (a manifest
    whose upstream config is absent or refused still applies). Prepare reports a SEC-009-refused config as the typed MR_BUILDER_CONFIG_REFUSED."""
    a_root, a_base = _repo(tmp_path / "repos" / "liba", "liba")
    b_root, b_base = _repo(tmp_path / "repos" / "libb", "libb")
    refused = tmp_path / "upstream-kriya.yaml"
    refused.write_text("autonomy:\n  containment_backend: oci\n")   # a security-authority field from a path outside the workspace: SEC-009 refuses it
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema": mc.MANIFEST_SCHEMA, "goal": GOAL, "repositories": [
        {"name": "liba", "root": str(a_root), "base_commit": a_base, "write_paths": ["liba"], "config": str(refused),
         "publishes": {"group_id": "org.example", "artifact_id": "liba", "version": "1.0-SNAPSHOT"}},
        {"name": "libb", "root": str(b_root), "base_commit": b_base, "write_paths": ["libb"], "depends_on": "liba"}]}))
    built = []
    real = mc.contained_builder_for
    monkeypatch.setattr(mc, "contained_builder_for", lambda spec: built.append(spec.name) or real(spec))
    assert mc._real_coordinator(str(manifest), promotes=False).builder is None and built == []
    with pytest.raises(mc.MRCoordinatorRefused) as refusal:
        mc.run_prepare(str(manifest))
    assert refusal.value.reason_code == mc.MR_BUILDER_CONFIG_REFUSED and "CONFIG_AUTHORITY_REFUSED" in refusal.value.detail and built == ["liba"]


def test_the_builder_uses_the_configuration_the_upstream_run_resolves_in_its_own_root(tmp_path, monkeypatch):
    """No `config` in the manifest: the builder uses the upstream root's own kriya.yaml, resolved as a run started THERE resolves it - not the
    coordinator's working directory and not the packaged defaults (the operator's approval of that folder is honoured only that way)."""
    root, base = _repo(tmp_path / "liba", "liba")
    (root / "kriya.yaml").write_text("autonomy:\n  run_verification_enabled: false\n")    # a non-default value only that folder declares
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    spec = mc.RepositorySpec("liba", str(root.resolve()), base, ("liba",), mc.Publication("org.example", "liba", "1.0-SNAPSHOT"))
    builder = mc.contained_builder_for(spec)
    export = tmp_path / "export"
    export.mkdir()
    assert builder.validator_factory(str(export)).autonomy_cfg.run_verification_enabled is False
    assert os.getcwd() == str(elsewhere.resolve()), "the coordinator's working directory is restored"


@pytest.mark.parametrize("mode, digest", [("prepare", None), ("preflight", None), ("apply", "d" * 64)])
def test_every_repository_part_is_handed_its_operator_write_scope_and_nothing_else_can_set_one(tmp_path, monkeypatch, mode, digest):
    """MR-2 early write scope: the coordinator hands each child exactly the manifest's write_paths (every mode); the run reads it from its MR
    options only (mr_prepare.mr_write_scope_of), and a scope outside an MR run or a malformed one is a typed refusal, never ignored."""
    from kriya.tools import process
    from kriya.workflow import mr_prepare

    seen = []

    class Done:
        returncode = 0

        async def communicate(self):
            return b'{\n "status": "ready_to_apply"\n}\n', b""

    async def spawn(*argv, **_kwargs):
        seen.append(list(argv))
        return Done()

    monkeypatch.setattr(process, "spawn_subprocess_exec_fail_closed", spawn)
    runner = mc.CliRepositoryRunner("kriya", write_paths={"/r": ("src/main/x.java", "src/test/x")}, extra_args={"/r": ("--json-extra",)})
    asyncio.run(runner.run("/r", "GOAL", mr_mode=mode, mr_set_digest=digest))
    argv = seen[0]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--mr-write-path"] == ["src/main/x.java", "src/test/x"]
    assert argv[-1] == "GOAL" and argv.index("--mr-write-path") < argv.index("--json")
    assert mr_prepare.mr_write_scope_of({"mr_mode": mode, "mr_write_paths": ["src/main/x.java"]}) == ("src/main/x.java",)
    assert mr_prepare.mr_write_scope_of({"mr_mode": mode}) is None
    for bad in ({"mr_write_paths": ["a"]}, {"mr_mode": mode, "mr_write_paths": ["/abs"]}, {"mr_mode": mode, "mr_write_paths": ["a/../b"]},
                {"mr_mode": mode, "mr_write_paths": []}):
        with pytest.raises(mr_prepare.PreparedApplyRefused) as refused:
            mr_prepare.mr_write_scope_of(bad)
        assert refused.value.reason_code == mr_prepare.MR_MODE_INVALID


# ----------------------------------------------------------------------------- MR-2 run 4: the sealed authority on the FINAL candidate

MR4_GOAL = "Add helper() returning 'from-a-candidate' to liba/helper.py. In libb, call helper() from libb/use.py."


def _mr4_bind(tmp_path, *, with_authority: bool = True):
    """Binds what `kriya generate --mr-mode prepare --verification-authority ... --requirement-disposition ...` binds (kriya/application/run.py),
    through the CLI's own binders: an authority covering REQ-1 and the operator's OUT_OF_SCOPE disposition of REQ-2 (the other repository's)."""
    from kriya.cli import _bind_requirement_disposition, _bind_verification_authority
    from kriya.workflow.authority_bundle import authority_template
    from kriya.workflow.requirement_contract import requirement_set_for
    from kriya.workflow.requirement_disposition import OUT_OF_SCOPE, disposition_template

    def bind(engine, workspace):
        cfg = engine.kernel.config
        requirements = requirement_set_for(MR4_GOAL, None)
        assert requirements.ids == ["REQ-1", "REQ-2"]
        base = _git(workspace, "rev-parse", "HEAD")
        operator = tmp_path / "operator"
        (operator / "bundle" / "oracle").mkdir(parents=True)
        (operator / "bundle" / "oracle" / "verify.sh").write_text("#!/bin/sh\nexit 0\n")
        manifest = authority_template(str(operator / "bundle"), requirements, MR4_GOAL, base_revision=base, language="python", build_tool="none",
                                      verify=["sh", "oracle/verify.sh"], prepare=None, covers=[("REQ-1", "BEHAVIOR", "GENERAL", "operator oracle")],
                                      authority_id="mr4-repro")
        (operator / "bundle" / "manifest.json").write_text(json.dumps(manifest))
        disposition = disposition_template(requirements, MR4_GOAL, [("REQ-2", None)], base_revision=base, operator_identity="owner", issued_at="t")
        disposition["dispositions"][0].update({"disposition": OUT_OF_SCOPE, "reason": "libb's work", "evidence": ["test"]})
        (operator / "disposition.json").write_text(json.dumps(disposition))
        engine.requirement_dispositions = _bind_requirement_disposition(cfg, str(operator / "disposition.json"), MR4_GOAL, str(workspace))
        if with_authority:
            bundle = _bind_verification_authority(cfg, str(operator / "bundle" / "manifest.json"), MR4_GOAL, str(workspace))
            engine.verification_authority_bundle = bundle
            engine.verification_authorities = (bundle.authority(),)
    return bind


@pytest.mark.parametrize("case", ["pass", "fail", "unbound"])
def test_the_sealed_authority_runs_on_the_final_candidate_and_closes_its_requirement_in_mr_prepare(tmp_path, monkeypatch, case):
    """Run 4 (20261126T065434-ed09f92c): the unit passed every gate, yet REQ-1..3 - bound by the sealed contract to the Lang authority - stayed
    PENDING: with spec compliance off (mandatory in MR mode) the final gate ran no closer and anchored no evidence id. Only the authority
    EXECUTOR is substituted (a recorder); binding, contract, dispositions, production requirement policies, MR prepare and the final gate are
    real. pass: executed on the exact final candidate and closes REQ-1 with that evidence; fail: REQ-1 not closed, the run fails; unbound: no
    authority at the final gate is the typed AUTHORITY_NOT_BOUND and the run fails closed."""
    from kriya.workflow import authority_bundle as ab
    from kriya.workflow import workflow as wf

    calls, closer_attempts = [], []

    def recorder(bundle, candidate_root, *, state_root, validator_factory):
        helper = Path(candidate_root) / A_FILE
        calls.append({"candidate_root": os.path.realpath(candidate_root), "candidate": helper.read_text() if helper.exists() else None})
        verdict = ab.VERDICT_PASS if calls[-1]["candidate"] == A_SOURCE and case == "pass" else ab.VERDICT_FAIL   # judges the bytes given
        return ab.AuthorityRun(verdict=verdict, reason_code=ab.AUTHORITY_PASSED if verdict == ab.VERDICT_PASS else ab.AUTHORITY_FAILED,
                               reason="recorded")

    monkeypatch.setattr(ab, "run_authority_bundle", recorder)
    real_bound, real_closer = ab.bound_authority_bundle, wf.close_requirements_with_authority_bundle_evidence
    if case == "unbound":   # bound and sealed at admission, gone when the final gate asks for it
        monkeypatch.setattr(ab, "bound_authority_bundle", lambda engine: real_bound(engine) if not calls else None)

    def closer(*args, **kwargs):
        closer_attempts.extend(out := real_closer(*args, **kwargs))
        return out

    monkeypatch.setattr(wf, "close_requirements_with_authority_bundle_evidence", closer)

    def production(cfg):
        cfg.autonomy.requirement_unknown_policy = "block"       # the production profile's forced values (kriya/config/resolution.py)
        cfg.autonomy.requirement_unverified_policy = "block"

    run = run_enforce(tmp_path, plan=_plan(A_FILE), goal=MR4_GOAL, mode="guardrails", units={"s1": (A_FILE, A_SOURCE)},
                      base_files={"README.md": "base\n", "liba/__init__.py": ""}, configure=production, bind_engine=_mr4_bind(tmp_path),
                      execute_kwargs={"mr_mode": "prepare", "mr_write_paths": ["liba"]})
    result = run.result.legacy_result
    truth = result.get("requirement_truth") or {}
    assert calls and calls[0]["candidate"] is None, "the baseline authority run judges the unchanged workspace"
    final = [c for c in calls[1:] if c["candidate"] == A_SOURCE]
    terminal = [a for a in closer_attempts if a.get("requirement") == "REQ-1"]
    if case == "unbound":
        assert not final and [a["reason_code"] for a in terminal][-1:] == [ab.AUTHORITY_NOT_BOUND]
        assert truth.get("status") == "OPEN_REQUIREMENTS" and result.get("status") != "ready_to_apply"
        return
    assert final and all(c["candidate_root"] != calls[0]["candidate_root"] for c in final), "executed on the final candidate, not the workspace"
    if case == "pass":
        assert terminal and terminal[-1]["closed"] is True and terminal[-1]["outcome"] == "human_accepted", terminal
        assert truth.get("status") == "RESOLVED_WITH_OPERATOR_ACCEPTANCE" and truth.get("accepted") == 1, truth
        assert result.get("status") == "ready_to_apply", (result.get("status"), result.get("error"))
    else:
        assert terminal and terminal[-1]["closed"] is False, terminal
        assert truth.get("status") != "RESOLVED_WITH_OPERATOR_ACCEPTANCE" and result.get("status") != "ready_to_apply", truth


# ----------------------------------------------------------------------------- MR-2: the full live path, rehearsed model-free (owner standing rule)

MR_FULL_GOAL = "Add helper() returning 'from-a-candidate' to liba/helper.py. In libb, add use() calling helper() in libb/use.py."
OWNER = {"REQ-1": "a", "REQ-2": "b"}


def _plan_claiming(path: str, requirement_id: str) -> EngineeringPlan:
    plan = _plan(path).model_dump()
    plan["subtasks"][0]["requirement_ids"] = [requirement_id]
    return EngineeringPlan.model_validate(plan)


def _plan_of_units(paths: Tuple[str, ...], requirement_id: str) -> EngineeringPlan:
    """Independent units s1..sN, one planned file each, all claiming ``requirement_id`` (the live Text plan's shape: four independent units,
    every one claiming REQ-4)."""
    plan = _plan(paths[0]).model_dump()
    template = plan["subtasks"][0]
    plan["subtasks"] = [{**template, "id": f"s{index + 1}", "description": f"write {path}", "requirement_ids": [requirement_id],
                         "provides": [f"unit_{index + 1}_work"],   # authoritative multi-stage plans declare semantic contracts (the live plan's form)
                         "planned_files": [{"path": path, "action": "create"}]} for index, path in enumerate(paths)]
    return EngineeringPlan.model_validate(plan)


def _planner_text(path: str, requirement_id: str, plan: Optional[EngineeringPlan] = None) -> str:
    """The Planner's structured-plan TEXT for that plan (what a live Planner returns): the real parse/build/hash path runs on it."""
    from kriya.workflow.plan_schema import PlannerStructuredOutput

    dumped = (plan or _plan_claiming(path, requirement_id)).model_dump(mode="json")
    return json.dumps({key: dumped[key] for key in PlannerStructuredOutput.model_fields if key in dumped}, indent=2)


class LivePathRunner(Runner):
    """Each repository's part exactly as the live run configures it: the production requirement policies, the operator write scope, a plan
    claiming only that repository's requirement, its own sealed verification authority and the operator's LOCAL OUT_OF_SCOPE disposition of
    the other repository's requirement - bound through the CLI's own binders, from operator files made once (stable digests across modes)."""

    def __init__(self, tmp: Path, roots: Dict[str, Path], goal: str) -> None:
        super().__init__(tmp, roots)
        self.goal, self.operator = goal, {}
        self.b_source: Any = B_SOURCE          # B's scripted Developer (a callable reads each request)
        self.b_extra: Optional[Tuple[str, Any]] = None   # a second, independent B unit s2: (path, source)
        self.b_triage: Optional[Callable[[str], str]] = None   # B's scripted attribution-triage model (None: the harness default)
        self.developer_calls: list = []        # (repository, mode, Developer requests of that run)
        self.gate_outcomes: list = []          # (repository, mode, the gate outcome types the run's units recorded)

    def _operator_files(self, name: str, workspace: Path) -> Tuple[str, str]:
        from kriya.workflow.authority_bundle import authority_template
        from kriya.workflow.requirement_contract import requirement_set_for
        from kriya.workflow.requirement_disposition import OUT_OF_SCOPE, disposition_template

        if name not in self.operator:
            requirements, base = requirement_set_for(self.goal, None), _git(workspace, "rev-parse", "HEAD")
            mine = [rid for rid, owner in OWNER.items() if owner == name]
            others = [rid for rid, owner in OWNER.items() if owner != name]
            folder = self.tmp / "operator" / name
            (folder / "bundle" / "oracle").mkdir(parents=True)
            (folder / "bundle" / "oracle" / "verify.sh").write_text("#!/bin/sh\nexit 0\n")
            manifest = authority_template(str(folder / "bundle"), requirements, self.goal, base_revision=base, language="python", build_tool="none",
                                          verify=["sh", "oracle/verify.sh"], prepare=None, authority_id=f"mr-{name}",
                                          covers=[(rid, "BEHAVIOR", "GENERAL", "operator oracle") for rid in mine])
            (folder / "bundle" / "manifest.json").write_text(json.dumps(manifest))
            disposition = disposition_template(requirements, self.goal, [(rid, None) for rid in others], base_revision=base,
                                               operator_identity="owner", issued_at="t")
            for entry in disposition["dispositions"]:
                entry.update({"disposition": OUT_OF_SCOPE, "reason": "the other repository's work", "evidence": ["coverage map"]})
            (folder / "disposition.json").write_text(json.dumps(disposition))
            self.operator[name] = (str(folder / "bundle" / "manifest.json"), str(folder / "disposition.json"))
        return self.operator[name]

    def _bind(self, name: str):
        from kriya.cli import _bind_requirement_disposition, _bind_verification_authority

        def bind(engine, workspace):
            manifest, disposition = self._operator_files(name, Path(workspace))
            cfg = engine.kernel.config
            bundle = _bind_verification_authority(cfg, manifest, self.goal, str(workspace))
            engine.verification_authority_bundle, engine.verification_authorities = bundle, (bundle.authority(),)
            engine.requirement_dispositions = _bind_requirement_disposition(cfg, disposition, self.goal, str(workspace))
        return bind

    async def run(self, root: str, goal: str, *, mr_mode: str, mr_set_digest: Optional[str] = None) -> Dict[str, Any]:
        name = "a" if Path(root) == self.roots["a"].resolve() else "b"
        self.calls.append((name, mr_mode))

        def production(cfg):
            cfg.autonomy.requirement_unknown_policy = "block"
            cfg.autonomy.requirement_unverified_policy = "block"

        path, source, rid = (A_FILE, A_SOURCE, "REQ-1") if name == "a" else (B_FILE, self.b_source, "REQ-2")
        kwargs = {"mr_mode": mr_mode, **({"mr_set_digest": mr_set_digest} if mr_set_digest else {}), "mr_write_paths": ["liba" if name == "a" else "libb"]}
        plan, units = _plan_claiming(path, rid), {"s1": (path, source)}
        if name == "b" and self.b_extra is not None:
            plan, units = _plan_of_units((path, self.b_extra[0]), rid), {"s1": (path, source), "s2": self.b_extra}
        run = await asyncio.to_thread(
            run_enforce, self.tmp / name, plan=plan, goal=goal, mode="guardrails", units=units,
            existing_workspace=self.roots[name], execute_kwargs=kwargs, configure=production, bind_engine=self._bind(name),
            on_tests=None if name == "a" else self._b_tests, planner_text=_planner_text(path, rid, plan),
            triage_reply=self.b_triage if name == "b" else None)
        self.developer_calls.append((name, mr_mode, list(run.developer_calls)))
        self.gate_outcomes.append((name, mr_mode, [outcome.get("type") for outcome in run.gate_outcomes]))
        return run.result.legacy_result


def _full_live_path(tmp_path: Path):
    a_root, a_base = _repo(tmp_path / "repos" / "liba", "liba")
    b_root, b_base = _repo(tmp_path / "repos" / "libb", "libb")
    manifest = mc.parse_manifest({
        "schema": mc.MANIFEST_SCHEMA, "goal": MR_FULL_GOAL, "repositories": [
            {"name": "liba", "root": str(a_root), "base_commit": a_base, "write_paths": ["liba"],
             "publishes": {"group_id": "org.example", "artifact_id": "liba", "version": "1.0-SNAPSHOT"}},
            {"name": "libb", "root": str(b_root), "base_commit": b_base, "write_paths": ["libb"], "depends_on": "liba"}]})
    return manifest, LivePathRunner(tmp_path, {"a": a_root, "b": b_root}, MR_FULL_GOAL), a_root, b_root


def test_the_whole_mr_live_path_goes_through_with_authorities_dispositions_scopes_and_production_policies(tmp_path, monkeypatch):
    """Owner standing rule (2026-11-26): before any live run, every stage the live run reaches is rehearsed with the live configuration shape.
    A prepare -> A preflight -> promotion -> B prepare (consuming A's promoted artifact) -> B preflight -> one global approval -> A apply ->
    B apply, each repository verified at its final gate by ITS sealed authority on ITS exact final candidate, the other's statement
    dispositioned locally. Only the model transport, the build/test gates and the authority EXECUTOR (a recorder that judges the bytes it is
    given) are scripted."""
    from kriya.workflow import authority_bundle as ab

    manifest, runner, a_root, b_root = _full_live_path(tmp_path)
    executions = []

    def recorder(bundle, candidate_root, *, state_root, validator_factory):
        import tempfile

        from kriya.tools.containment import declare_execution_copy

        path, source = (A_FILE, A_SOURCE) if bundle.authority_id == "mr-a" else (B_FILE, B_SOURCE)
        target = Path(candidate_root) / path
        ok = target.exists() and target.read_text() == source
        if bundle.authority_id == "mr-b":
            # exactly the real executor's shape (run_authority_bundle): the given factory's validator on a declared execution copy - its
            # contained build must carry A's PROMOTED bytes through the protected mount, or B's authority could never compile
            export = tempfile.mkdtemp(dir=str(tmp_path))
            validator = validator_factory(export)
            declare_execution_copy(validator, export)
            with validator.dependency_cache_scope():
                profile, _backend = validator.build_containment_profile_and_backend(
                    dependency_cache_path=validator._maven_cache_dir(), dependency_cache_writable=True)  # pylint: disable=protected-access
            ok = ok and "from-a-candidate" in _bound_liba_jar(profile)
        executions.append((bundle.authority_id, os.path.realpath(candidate_root), ok))
        return ab.AuthorityRun(verdict=ab.VERDICT_PASS if ok else ab.VERDICT_FAIL,
                               reason_code=ab.AUTHORITY_PASSED if ok else ab.AUTHORITY_FAILED, reason="recorded")

    monkeypatch.setattr(ab, "run_authority_bundle", recorder)
    coordinator = mc.MRCoordinator(manifest, runner, Builder())
    state = asyncio.run(coordinator.prepare())
    assert state["global_state"] == mc.READY_FOR_APPROVAL, state["events"][-1]
    assert runner.b_saw_a and all(runner.b_saw_a), "B was verified against A's promoted candidate"
    for authority, root in (("mr-a", a_root), ("mr-b", b_root)):
        judged = [ok for aid, where, ok in executions if aid == authority and where != os.path.realpath(root)]
        assert judged and all(judged), f"{authority} must PASS on its final candidate(s): {executions}"
    final = asyncio.run(coordinator.apply(_approve(state, coordinator)))
    assert final["global_state"] == mc.APPLIED, final["events"][-3:]
    assert (a_root / A_FILE).read_text() == A_SOURCE and (b_root / B_FILE).read_text() == B_SOURCE
    assert [call for call in runner.calls] == [("a", "prepare"), ("a", "preflight"), ("b", "prepare"), ("b", "preflight"), ("a", "apply"), ("b", "apply")]
    record = coordinator.state()["repositories"]
    assert record["liba"]["prepare_result"]["status"] == "ready_to_apply" and record["libb"]["apply_result_full"]["status"] is not None, \
        "each child's complete structured result is kept with its repository and mode"


# ----------------------------------------------------------------------------- MR-2 run 7: final-authority repair, rehearsed on the full live path

B_PARTIAL = "from liba.helper import helper\n\ndef use():\n    return None\n"     # passes B's unit gates; B's sealed authority refuses it
RECOVERY_HEADER = "--- FINAL ACCEPTANCE FAILURE RECOVERY ---"
EARLY_HEADER = "REQUIREMENT ACCEPTANCE FAILURE:"   # EARLY-REQUIREMENT-ACCEPTANCE-001: the sealed refusal inside the owning unit
B_EXTRA_FILE, B_EXTRA_SOURCE = "libb/extra.py", "def extra():\n    return 'extra'\n"   # an independent second B unit's work
B_ORACLE_OUTPUT = f"ORACLE FAIL [MIGRATION] use() does not call helper() in [{B_FILE}]"


@pytest.mark.parametrize("case", ["repaired", "no_progress", "unauthorized", "unavailable", "apply_fail"])
def test_a_final_authority_refusal_in_prepare_reopens_the_owner_on_the_current_candidate(tmp_path, monkeypatch, case):
    """MR-2 run 7 (FINAL-AUTHORITY-REPAIR-001), on the whole live path (real controller, coordinator, CLI binders, production policies,
    operator write scopes; only the model transport, the build/test gates and the authority EXECUTOR scripted - the executor judges the
    bytes it is given and, like the real one, refuses the base tree at admission). B's first candidate passes its unit gates but its sealed
    authority refuses it at the final gate, naming B's file:
      repaired     - (two units; the refused file is s1's, s2 runs last) s2's early check judges the integrated candidate, the refusal names
                     s1's file so it is NOT s2's retry (EARLY-REQUIREMENT-ACCEPTANCE-001 ownership); the final gate reopens s1 ON THE CURRENT
                     CANDIDATE with the authority's output, s1 repairs (its early check passes), the final gate passes, the prepared record
                     carries the repaired bytes (the model-free apply replays them and its final gate passes): APPLIED;
      no_progress  - (one unit) the early check refuses the unit's candidate inside the unit, with the authority's output; the unit keeps
                     returning the same bytes, whose verdict is reused (never re-judged): the unit stops typed, nothing applied, A never redone;
      unauthorized - (one unit) after the early refusal the unit writes outside its planned file: refused, never folded, nothing applied;
      unavailable  - the authority could not judge the final candidate (no runtime): no Developer is ever reopened (typed INELIGIBLE);
      apply_fail   - prepare passed; the authority refuses the replayed candidate in the model-free apply: B stops typed, no model call."""
    from kriya.workflow import authority_bundle as ab
    from kriya.workflow import final_authority_repair as far

    manifest, runner, a_root, b_root = _full_live_path(tmp_path)
    recovery_requests: List[str] = []

    def b_source(request: str):
        if RECOVERY_HEADER in request or EARLY_HEADER in request:
            recovery_requests.append(request)
            return {"repaired": B_SOURCE, "no_progress": B_PARTIAL, "unauthorized": ("libb/other.py", B_SOURCE)}[case]
        return B_SOURCE if case == "apply_fail" else B_PARTIAL

    runner.b_source = b_source
    if case == "repaired":   # the live Text shape: several independent units claiming the requirement; only the named file's owner is reopened
        runner.b_extra = (B_EXTRA_FILE, B_EXTRA_SOURCE)
    judged: List[Tuple[str, str, str]] = []

    def executor(bundle, candidate_root, *, state_root, validator_factory):
        del state_root, validator_factory
        path, expected = (A_FILE, A_SOURCE) if bundle.authority_id == "mr-a" else (B_FILE, B_SOURCE)
        target = Path(candidate_root) / path
        content = target.read_text() if target.exists() else ""
        mode = runner.calls[-1][1]
        digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        if bundle.authority_id == "mr-b" and case == "unavailable" and content:
            judged.append((bundle.authority_id, mode, "unavailable"))
            return ab.AuthorityRun(verdict=ab.VERDICT_INDETERMINATE, reason_code=ab.AUTHORITY_EXECUTION_UNAVAILABLE, reason="no runtime",
                                   candidate_digest=digest)
        extra = Path(candidate_root) / B_EXTRA_FILE
        ok = (content == expected and not (bundle.authority_id == "mr-b" and case == "apply_fail" and mode == "apply")
              and not (bundle.authority_id == "mr-b" and case == "repaired" and (not extra.exists() or extra.read_text() != B_EXTRA_SOURCE)))
        judged.append((bundle.authority_id, mode, "PASS" if ok else "FAIL"))
        return ab.AuthorityRun(verdict=ab.VERDICT_PASS if ok else ab.VERDICT_FAIL, reason_code=ab.AUTHORITY_PASSED if ok else ab.AUTHORITY_FAILED,
                               reason="recorded", candidate_digest=digest,
                               verify_result={"returncode": 0 if ok else 1, "timeout": False,
                                              "stdout": "ORACLE PASS\n" if ok else B_ORACLE_OUTPUT + "\n", "stderr": ""})

    monkeypatch.setattr(ab, "run_authority_bundle", executor)
    coordinator = mc.MRCoordinator(manifest, runner, Builder())
    if case in ("repaired", "apply_fail"):
        state = asyncio.run(coordinator.prepare())
        assert state["global_state"] == mc.READY_FOR_APPROVAL, state["events"][-1]
    else:
        with pytest.raises(mc.MRCoordinatorRefused):
            asyncio.run(coordinator.prepare())
        state = coordinator.state()
    b_prepare = json.dumps(coordinator.state()["repositories"]["libb"].get("prepare_result"), default=str)
    from kriya.control.persistence import load_prepared_candidate

    prepared_units = dict((load_prepared_candidate(str(b_root)) or {}).get("accepted_units") or {})
    if case == "repaired":
        # AUTHORITY-OUTPUT-CONFIDENTIALITY-001: the reopened owner learns the refused requirement and that the check named its file, never the
        # hidden check's own line
        assert len(recovery_requests) == 1 and B_ORACLE_OUTPUT not in recovery_requests[0], recovery_requests
        assert f'It names these files of the candidate: ["{B_FILE}"]' in recovery_requests[0], recovery_requests
        assert far.FINAL_AUTHORITY_REPAIR_ACCEPTED in b_prepare, "the accepted repair is a typed recovery event of B's prepare"
        b_final = [verdict for authority, mode, verdict in judged if authority == "mr-b" and mode == "prepare"]
        # admission (base), s2's early check (s1's file refused: not s2's), the final gate, s1's repaired early check, the final gate again
        assert b_final == ["FAIL", "FAIL", "FAIL", "PASS", "PASS"], judged
        final = asyncio.run(coordinator.apply(_approve(state, coordinator)))
        assert final["global_state"] == mc.APPLIED, final["events"][-3:]
        assert ("mr-b", "apply", "PASS") in judged, judged       # the apply replays the REPAIRED bytes and its final gate passes
        assert (a_root / A_FILE).read_text() == A_SOURCE and (b_root / B_FILE).read_text() == B_SOURCE
        assert (b_root / B_EXTRA_FILE).read_text() == B_EXTRA_SOURCE, "the other unit's accepted work is applied untouched"
        assert runner.calls == [("a", "prepare"), ("a", "preflight"), ("b", "prepare"), ("b", "preflight"), ("a", "apply"), ("b", "apply")]
        b_developer = {mode: calls for name, mode, calls in runner.developer_calls if name == "b"}
        assert not b_developer["preflight"] and not b_developer["apply"], "a preflight or an apply never calls the model"
        assert b_developer["prepare"].count("s2") == 1 and b_developer["prepare"].count("s1") == 2, \
            f"only the owner of the named file is reopened: {b_developer['prepare']}"
        assert set(prepared_units) == {"s1", "s2"}, prepared_units
        return
    if case == "apply_fail":
        final = asyncio.run(coordinator.apply(_approve(state, coordinator)))
        assert final["global_state"] not in (mc.APPLIED, mc.READY_FOR_APPROVAL), final["global_state"]
        assert ("mr-b", "apply", "FAIL") in judged and not recovery_requests, judged
        b_developer = {mode: calls for name, mode, calls in runner.developer_calls if name == "b"}
        assert not b_developer["apply"], "a FAIL in the model-free apply never calls the model"
        assert not (b_root / B_FILE).exists(), "B's refused candidate is not applied"
        return
    assert state["global_state"] != mc.READY_FOR_APPROVAL
    assert not (b_root / B_FILE).exists() and not (b_root / "libb" / "other.py").exists(), "nothing unverified reaches B's workspace"
    assert runner.calls == [("a", "prepare"), ("a", "preflight"), ("b", "prepare")], "A's verified work is never redone for B's failure"
    if case == "unavailable":
        assert not recovery_requests and far.FINAL_AUTHORITY_REPAIR_INELIGIBLE in b_prepare and ab.AUTHORITY_EXECUTION_UNAVAILABLE in b_prepare
        return
    # EARLY-REQUIREMENT-ACCEPTANCE-001: the one unit owns the refused file, so the refusal is ITS retry, inside the unit - never a final-gate
    # reopen. Its repeated identical candidate is never judged again (the verdict is reused). AUTHORITY-OUTPUT-CONFIDENTIALITY-001: the retry
    # carries the refusal and the named file, never the hidden check's output.
    assert recovery_requests and all(EARLY_HEADER in r and B_ORACLE_OUTPUT not in r and f'["{B_FILE}"]' in r for r in recovery_requests), \
        recovery_requests
    assert not any(RECOVERY_HEADER in r for r in recovery_requests), "no final-gate reopen: the unit itself was refused"
    assert far.FINAL_AUTHORITY_REPAIR_ACCEPTED not in b_prepare
    b_judged = [verdict for authority, mode, verdict in judged if authority == "mr-b" and mode == "prepare" and verdict != "unavailable"]
    assert b_judged == ["FAIL", "FAIL"], f"admission, then ONE early verdict for the one refused candidate: {judged}"


# ----------------------------------------------------------------------------- ATTRIBUTED-OWNER-CORROBORATION-001: a refusal naming no file

B_UNNAMED_OUTPUT = "ORACLE FAIL [MIGRATION] use() does not call helper()"   # the sealed authority's output names no planned file


@pytest.mark.parametrize("case", ["corroborated", "corroborated_unchanged", "eligible_but_wrong", "unknown_file", "ambiguous", "unparsable"])
def test_a_final_authority_refusal_naming_no_file_reopens_only_a_corroborated_attributed_owner(tmp_path, monkeypatch, case):
    """Scenario C rehearsal 20261203T073103Z (owner ruling 2026-12-03), on the whole live path: B has two units both claiming REQ-2 and its
    sealed authority refuses the integrated candidate with an output that names no file, so the deterministic rule is silent
    (FINAL_AUTHORITY_OWNER_UNKNOWN before this slice). The one attribution owner's advisory triage is asked; its answer selects an owner
    only when it corroborates exactly one eligible owner, and the sealed authority judges the repaired candidate again:
      corroborated           - triage names s1's file: s1 (only) is reopened with the authority's output, repairs, the authority PASSes;
      corroborated_unchanged - triage names s1's file, s1 returns the same bytes: no repair, the refusal stands, nothing applied;
      eligible_but_wrong     - triage names s2's file (wrong but a real eligible owner): s2 is reopened once, cannot satisfy the authority,
                               the refusal stands - a wrong advisory answer costs one bounded reopen, never a success;
      unknown_file / ambiguous / unparsable - no owner is corroborated: nobody is reopened, the typed FINAL_AUTHORITY_OWNER_UNKNOWN stands."""
    from kriya.workflow import authority_bundle as ab
    from kriya.workflow import final_authority_repair as far

    manifest, runner, a_root, b_root = _full_live_path(tmp_path)
    recovery_requests: List[str] = []
    triage_prompts: List[str] = []

    def b_source(request: str):
        if RECOVERY_HEADER in request or EARLY_HEADER in request:
            recovery_requests.append(request)
            return B_SOURCE if case == "corroborated" else B_PARTIAL
        return B_PARTIAL

    def extra_source(request: str):
        if RECOVERY_HEADER in request:
            recovery_requests.append(request)
        return B_EXTRA_SOURCE

    answers = {"corroborated": [B_FILE], "corroborated_unchanged": [B_FILE], "eligible_but_wrong": [B_EXTRA_FILE],
               "unknown_file": ["libb/other.py"], "ambiguous": [B_FILE, B_EXTRA_FILE]}

    def triage(user_prompt: str) -> str:
        triage_prompts.append(user_prompt)
        return "not json" if case == "unparsable" else json.dumps({"files": answers[case], "confidence": "medium", "reasoning": "scripted"})

    runner.b_source, runner.b_extra, runner.b_triage = b_source, (B_EXTRA_FILE, extra_source), triage
    judged: List[Tuple[str, str]] = []

    def executor(bundle, candidate_root, *, state_root, validator_factory):
        del state_root, validator_factory
        path, expected = (A_FILE, A_SOURCE) if bundle.authority_id == "mr-a" else (B_FILE, B_SOURCE)
        target = Path(candidate_root) / path
        content = target.read_text() if target.exists() else ""
        ok = content == expected
        judged.append((bundle.authority_id, "PASS" if ok else "FAIL"))
        return ab.AuthorityRun(verdict=ab.VERDICT_PASS if ok else ab.VERDICT_FAIL, reason_code=ab.AUTHORITY_PASSED if ok else ab.AUTHORITY_FAILED,
                               reason="recorded", candidate_digest="sha256:" + hashlib.sha256(content.encode()).hexdigest(),
                               verify_result={"returncode": 0 if ok else 1, "timeout": False,
                                              "stdout": "ORACLE PASS\n" if ok else B_UNNAMED_OUTPUT + "\n", "stderr": ""})

    monkeypatch.setattr(ab, "run_authority_bundle", executor)
    coordinator = mc.MRCoordinator(manifest, runner, Builder())
    if case == "corroborated":
        state = asyncio.run(coordinator.prepare())
        assert state["global_state"] == mc.READY_FOR_APPROVAL, state["events"][-1]
    else:
        with pytest.raises(mc.MRCoordinatorRefused):
            asyncio.run(coordinator.prepare())
        state = coordinator.state()
    events = (coordinator.state()["repositories"]["libb"].get("prepare_result") or {}).get("plan_recovery_events") or []
    final = [event for event in events if event.get("classification") == "FINAL_AUTHORITY_RECOVERY"]
    # AUTHORITY-OUTPUT-CONFIDENTIALITY-001: the triage and the reopened owner see the refused requirement, never the hidden check's output
    assert triage_prompts and all("refused the complete candidate" in prompt and "- REQ-2:" in prompt and B_UNNAMED_OUTPUT not in prompt
                                  for prompt in triage_prompts), "the attribution owner's triage saw the refusal, not the hidden output"
    assert all(B_UNNAMED_OUTPUT not in r for r in recovery_requests)
    reopened = [r for r in recovery_requests if RECOVERY_HEADER in r]
    b_judged = [verdict for authority, verdict in judged if authority == "mr-b"]
    if case == "corroborated":
        assert len(reopened) == 1 and "Reopened owner: s1" in reopened[0], reopened
        assert final[0]["reason_codes"] == [far.FINAL_AUTHORITY_REPAIR_ACCEPTED] and final[0]["owners_invoked"] == ["s1"]
        assert final[0]["attribution_basis"] == far.ATTRIBUTION_BASIS_CORROBORATED
        assert "PASS" in b_judged and b_judged.index("PASS") > b_judged.index("FAIL"), \
            f"refused, then the repaired candidate judged again and PASSED: {judged}"
        applied = asyncio.run(coordinator.apply(_approve(state, coordinator)))
        assert applied["global_state"] == mc.APPLIED and (b_root / B_FILE).read_text() == B_SOURCE
        assert (b_root / B_EXTRA_FILE).read_text() == B_EXTRA_SOURCE, "the other unit's accepted work is untouched"
        return
    assert state["global_state"] != mc.READY_FOR_APPROVAL and not (b_root / B_FILE).exists(), "nothing refused reaches B's workspace"
    assert "PASS" not in b_judged, judged
    if case in ("corroborated_unchanged", "eligible_but_wrong"):
        owner = "s1" if case == "corroborated_unchanged" else "s2"
        assert len(reopened) == 1 and f"Reopened owner: {owner}" in reopened[0], reopened
        assert final[0]["owners_invoked"] == [owner] and final[0]["attribution_basis"] == far.ATTRIBUTION_BASIS_CORROBORATED
        assert [event["reason_codes"] for event in final] == [[far.FINAL_AUTHORITY_REPAIR_NO_PROGRESS]] and final[0]["accepted_owners"] == [], final
        return
    assert not reopened, "an uncorroborated answer reopens nobody"
    assert [event["reason_codes"] for event in final] == [[far.FINAL_AUTHORITY_OWNER_UNKNOWN]], final
    # unknown_file: the attribution owner itself keeps only names of the candidate's planned files, so the answer names nothing
    expected = {"unknown_file": far.ATTRIBUTED_OWNER_NO_FILES, "ambiguous": far.ATTRIBUTED_OWNER_AMBIGUOUS,
                "unparsable": far.ATTRIBUTED_OWNER_NO_FILES}[case]
    assert expected in final[0]["detail"], final[0]["detail"]



REGRESSION_HEADER = "--- FINAL REGRESSION FAILURE RECOVERY ---"
B_EXTRA_REPAIRED = "def extra():\n    return 'extra-repaired'\n"


@pytest.mark.parametrize("case", ["repaired", "unattributable", "apply_regression"])
def test_a_multi_unit_mr_run_verifies_its_final_candidate_with_one_full_suite_and_repairs_the_named_owner(tmp_path, monkeypatch, case):
    """SO-A (owner ruling E, 2026-11-26) on the whole live path (real controller, coordinator, CLI binders, production policies; only the model
    transport, the build/test gates and the authority executor scripted). B's plan has two independent units: their unit gates run compile and
    focused tests only; the FULL suite runs once on B's final candidate (the plan sandbox) against a PRE baseline of B's untouched root, before
    B's final gates.
      repaired         - the final suite fails a test; the candidate-prefix replay (untouched root + units 1..k's accepted files, the same suite
                         and attribution) first reproduces it with s2's work: only s2 is reopened, once, with the fenced suite output; the suite and
                         the final gates run again and pass; the apply replays the repaired bytes and its own fresh final suite passes: APPLIED;
      unattributable   - the final candidate fails but no prefix reproduces it (an interaction): no Developer is reopened (typed OWNER_UNKNOWN),
                         nothing applied - the traceback naming a planned file is NOT ownership evidence;
      apply_regression - prepare passes; the model-free apply's fresh final suite regresses: B stops typed (global_regression_gap), no model call."""
    from kriya.workflow import authority_bundle as ab
    from kriya.workflow import final_regression as freg

    manifest, runner, a_root, b_root = _full_live_path(tmp_path)
    recovery_requests: List[str] = []

    def extra_source(request: str):
        if REGRESSION_HEADER in request:
            recovery_requests.append(request)
            return ("libb/extra.py", B_EXTRA_REPAIRED)
        return B_EXTRA_SOURCE

    runner.b_extra = (B_EXTRA_FILE, extra_source)
    suites: List[Tuple[str, str]] = []

    def b_tests(validator):
        tree = Path(validator.workspace_path).resolve()
        mode = runner.calls[-1][1]
        if tree == b_root.resolve():
            suites.append((mode, "baseline"))
            return {"success": True, "output": "libb/test_extra.py ..\n========== 2 passed in 0.01s =========="}
        prefix = "final_regression_prefix" in str(tree)   # SO-A's candidate-prefix replay: a full suite too
        if not prefix and not str(tree).endswith(os.path.join(".kriya", "worktree")):
            return {"success": True, "output": "libb/test_extra.py .\n========== 1 passed in 0.01s =========="}     # a unit's focused tests
        extra = (tree / B_EXTRA_FILE).read_text() if (tree / B_EXTRA_FILE).exists() else ""
        failing = ((case == "repaired" and extra == B_EXTRA_SOURCE) or (case == "unattributable" and not prefix)
                   or (case == "apply_regression" and mode == "apply"))
        suites.append((mode, ("PREFIX-" if prefix else "") + ("FAIL" if failing else "PASS")))
        if not failing:
            return {"success": True, "output": "libb/test_extra.py ..\n========== 2 passed in 0.01s =========="}
        where = "libb/extra.py:2: in extra"   # a traceback naming s2's planned file: never ownership evidence on its own
        # pytest's real report shape: the FAILURES section (one block per failing test, with its traceback), then the short summary
        return {"success": False, "output": "libb/test_extra.py F.\n"
                                            "=================================== FAILURES ===================================\n"
                                            "__________________________________ test_extra __________________________________\n"
                                            f"{where}\nE   AssertionError: expected 'extra-repaired'\n"
                                            "=========================== short test summary info ============================\n"
                                            "FAILED libb/test_extra.py::test_extra - AssertionError: expected 'extra-repaired'\n"
                                            "========== 1 failed, 1 passed in 0.02s =========="}

    runner.b_tests = b_tests

    def executor(bundle, candidate_root, *, state_root, validator_factory):
        del state_root, validator_factory
        path, expected = (A_FILE, A_SOURCE) if bundle.authority_id == "mr-a" else (B_FILE, B_SOURCE)
        target = Path(candidate_root) / path
        ok = target.exists() and target.read_text() == expected
        return ab.AuthorityRun(verdict=ab.VERDICT_PASS if ok else ab.VERDICT_FAIL, reason_code=ab.AUTHORITY_PASSED if ok else ab.AUTHORITY_FAILED,
                               reason="recorded", candidate_digest="sha256:" + hashlib.sha256((target.read_text() if target.exists() else "").encode()).hexdigest(),
                               verify_result={"returncode": 0 if ok else 1, "timeout": False, "stdout": "ORACLE PASS\n" if ok else "ORACLE FAIL\n", "stderr": ""})

    monkeypatch.setattr(ab, "run_authority_bundle", executor)
    coordinator = mc.MRCoordinator(manifest, runner, Builder())
    if case == "unattributable":
        with pytest.raises(mc.MRCoordinatorRefused):
            asyncio.run(coordinator.prepare())
        b_prepare = json.dumps(coordinator.state()["repositories"]["libb"].get("prepare_result"), default=str)
        assert not recovery_requests, "no owner is reopened on unattributable evidence"
        assert [v for mode, v in suites if mode == "prepare" and v.startswith("PREFIX-")] == ["PREFIX-PASS", "PREFIX-PASS"], suites
        assert freg.FINAL_REGRESSION_OWNER_UNKNOWN in b_prepare and "global_regression_gap" in b_prepare, b_prepare[-1500:]
        assert not (b_root / B_EXTRA_FILE).exists() and not (b_root / B_FILE).exists(), "nothing unverified reaches B's workspace"
        return
    state = asyncio.run(coordinator.prepare())
    assert state["global_state"] == mc.READY_FOR_APPROVAL, state["events"][-1]
    b_prepare = json.dumps(state["repositories"]["libb"].get("prepare_result"), default=str)
    prepare_suites = [verdict for mode, verdict in suites if mode == "prepare"]
    assert prepare_suites.count("baseline") == 1, f"the PRE baseline of the untouched root is captured once per run: {suites}"
    outcomes = {(name, mode): types for name, mode, types in runner.gate_outcomes}
    assert "regression_test" not in outcomes[("b", "prepare")], f"B's two units deferred their full suites: {outcomes[('b', 'prepare')]}"
    assert "regression_test" in outcomes[("a", "prepare")], "single-unit A keeps its unit full suite (outside SO-A's scope)"
    if case == "repaired":
        assert [v for v in prepare_suites if v in ("FAIL", "PASS")] == ["FAIL", "PASS"], suites
        assert [v for v in prepare_suites if v.startswith("PREFIX-")] == ["PREFIX-PASS", "PREFIX-FAIL"], \
            f"prefix s1 passes, prefix s1+s2 reproduces: s2 is the PROVEN owner: {suites}"
        assert "candidate_prefix" in b_prepare, b_prepare[-1500:]
        assert len(recovery_requests) == 1 and "libb/test_extra.py::test_extra" in recovery_requests[0], recovery_requests
        assert "<<<TEST SUITE OUTPUT" in recovery_requests[0] and B_EXTRA_FILE in recovery_requests[0]
        assert freg.FINAL_REGRESSION_REPAIR_ACCEPTED in b_prepare, b_prepare[-1500:]
        b_developer = {mode: calls for name, mode, calls in runner.developer_calls if name == "b"}
        assert b_developer["prepare"].count("s2") == 2 and b_developer["prepare"].count("s1") == 1, \
            f"only the owner the prefix replay proves is reopened: {b_developer['prepare']}"
    else:
        assert [v for v in prepare_suites if v != "baseline"] == ["PASS"], suites   # no regression: no prefix replay
    final = asyncio.run(coordinator.apply(_approve(state, coordinator)))
    b_developer = {mode: calls for name, mode, calls in runner.developer_calls if name == "b"}
    assert not b_developer["apply"], "an apply never calls the model"
    assert [v for mode, v in suites if mode == "apply" and v != "baseline"], "the apply verifies its replayed final candidate with a fresh suite"
    if case == "repaired":
        assert final["global_state"] == mc.APPLIED, final["events"][-3:]
        assert (b_root / B_EXTRA_FILE).read_text() == B_EXTRA_REPAIRED and (b_root / B_FILE).read_text() == B_SOURCE
        return
    assert final["global_state"] != mc.APPLIED, final["global_state"]
    assert "global_regression_gap" in json.dumps(final, default=str), "the apply's regression is the typed stop"
    assert not (b_root / B_EXTRA_FILE).exists(), "B's regressed candidate is not applied"


def test_run7_authority_attempts_are_actionable_and_attributed_to_the_owner_of_the_named_file():
    """The classifier and the attribution on run 7's own recorded attempt shape (commons-text, REQ-4/REQ-5, verbatim output), and their
    refusals: a not-bound, unavailable or indeterminate authority is never repairable; a named path no unit plans authorizes nothing; with no
    named file only a SINGLE claiming unit is an owner; another open gap makes the whole failure ineligible."""
    from kriya.workflow import authority_bundle as ab
    from kriya.workflow import final_authority_repair as far
    from kriya.workflow.terminal_gate_service import TerminalGateReport

    output = "ORACLE FAIL [MIGRATION] Validate.isTrue(x != null, ...) remains in [src/main/java/org/apache/commons/text/StringSubstitutor.java]\n"
    run7 = [{"requirement": rid, "claim": "BEHAVIOR", "kind": "external_acceptance_command", "closed": False, "verdict": "FAIL",
             "reason_code": "AUTHORITY_FAILED", "violated": True, "candidate_digest": "sha256:" + "0" * 64,
             "verify": {"returncode": 1, "stdout_tail": output, "stderr_tail": "Picked up JAVA_TOOL_OPTIONS: -Duser.home=/kriya/tmp\n"}}
            for rid in ("REQ-4", "REQ-5")]
    actionable, blocking = ab.actionable_authority_failures(run7)
    assert sorted(actionable) == ["REQ-4", "REQ-5"] and not blocking and "StringSubstitutor.java" in actionable["REQ-4"]
    for refusal in ({"reason_code": ab.AUTHORITY_NOT_BOUND, "verdict": None}, {"reason_code": ab.AUTHORITY_EXECUTION_UNAVAILABLE, "verdict": "INDETERMINATE"},
                    {"reason_code": ab.AUTHORITY_FAILED, "verdict": "FAIL", "violated": False}, {"candidate_digest": None}):
        not_repairable = [{**run7[0], **refusal}]
        assert ab.actionable_authority_failures(not_repairable) == ({}, not_repairable), refusal

    def unit(uid: str, path: str, rids: List[str]) -> Dict[str, Any]:
        return {"id": uid, "description": uid, "execution_method": "model", "depends_on": [], "requirement_ids": rids,
                "planned_files": [{"path": path, "action": "modify"}]}

    base = _plan(B_FILE).model_dump(mode="json")
    plan = EngineeringPlan.model_validate({**base, "subtasks": [
        unit("s1", "src/main/java/org/apache/commons/text/StringSubstitutor.java", ["REQ-4", "REQ-5"]),
        unit("s2", "src/main/java/org/apache/commons/text/StrSubstitutor.java", ["REQ-4", "REQ-5"])]})
    assert far.attribute_owners(plan, actionable) == (["s1"], "planned_file")
    elsewhere = {rid: "remains in [src/main/java/Unplanned.java]" for rid in actionable}
    assert far.attribute_owners(plan, elsewhere) == ([], ""), "two claimants and no planned file named: unknown attribution"
    single = EngineeringPlan.model_validate({**base, "subtasks": [unit("s1", "a/A.java", ["REQ-4"]), unit("s2", "b/B.java", ["REQ-9"])]})
    assert far.attribute_owners(single, {"REQ-4": "no path here"}) == (["s1"], "requirement")
    # PLAIN-GENERATE-FINAL-REPAIR-001: no claim at all - the plan's ONE mutating unit owns the refused code; two unclaimed units stay unknown
    sole = EngineeringPlan.model_validate({**base, "subtasks": [unit("s1", "a/A.java", [])]})
    assert far.attribute_owners(sole, {"REQ-4": "Tests run: 6, Failures: 1 in VetOracleTests"}) == (["s1"], "sole_mutating_unit")
    two = EngineeringPlan.model_validate({**base, "subtasks": [unit("s1", "a/A.java", []), unit("s2", "b/B.java", [])]})
    assert far.attribute_owners(two, {"REQ-4": "no path here"}) == ([], ""), "several unclaimed units: unknown attribution, typed stop"
    failed = TerminalGateReport(ran=True, requirement_gap="REQ-4 violated")
    assert far.ineligibility(failed, actionable, [], ["REQ-4", "REQ-5"]) is None
    assert far.ineligibility(TerminalGateReport(ran=True, requirement_gap="x", static_analysis_gap="finding"), actionable, [], ["REQ-4"])
    assert far.ineligibility(failed, actionable, [], ["REQ-4", "REQ-5", "REQ-6"]), "a requirement open for another reason is not repairable"
    assert far.ineligibility(failed, actionable, [{"requirement": "REQ-6", "reason_code": ab.AUTHORITY_TIMEOUT}], ["REQ-4"])



# ----------------------------------------------------------------------------- PLAIN-GENERATE-FINAL-REPAIR-001 (release kriya-0.1.0-local.1)

A_WRONG = "def helper():\n    return 'not-the-candidate'\n"     # passes the unit gates; the sealed authority refuses it


@pytest.mark.parametrize("shape", ["output_names_the_file", "unclaimed_single_unit"])
def test_a_plain_generate_whose_final_candidate_the_authority_refuses_is_repaired_and_put_to_the_person_again(tmp_path, monkeypatch, shape):
    """MEASURED in the release rehearsal (2026-11-27): a plain `kriya generate` (no MR mode, the CLI's and the desktop launch's path) whose
    first candidate passed its unit gates but was refused by the sealed authority ended FAILED - the bounded repair ran only in an MR prepare.
    Since EARLY-REQUIREMENT-ACCEPTANCE-001 the sole unit's refusal is its own early retry (asserted below); the final-gate reopen remains
    for a refusal no unit could take early (tests/test_mr2_coordinator.py "repaired": the refused file belongs to an earlier unit).
    Owner ruling 2026-11-27: a GENERATING plain run repairs exactly as a prepare does. The owner of the refused file is reopened ONCE with the
    authority's output (fenced, untrusted), the final gate runs again on the repaired candidate, the person is asked AGAIN for the changed
    batch (human-in-the-loop: the repaired candidate is reviewed again and the complete change is confirmed after every gate), and only the repaired, authority-PASSED bytes are written."""
    from kriya.workflow import authority_bundle as ab
    from kriya.workflow import final_authority_repair as far

    _manifest, runner, a_root, _b_root = _full_live_path(tmp_path)
    recovery_requests: List[str] = []
    judged: List[str] = []

    def a_source(request: str):
        if RECOVERY_HEADER in request or EARLY_HEADER in request:
            recovery_requests.append(request)
            return A_SOURCE
        return A_WRONG

    def executor(bundle, candidate_root, *, state_root, validator_factory):
        del state_root, validator_factory
        target = Path(candidate_root) / A_FILE
        content = target.read_text() if target.exists() else ""
        ok = content == A_SOURCE
        judged.append("PASS" if ok else "FAIL")
        return ab.AuthorityRun(verdict=ab.VERDICT_PASS if ok else ab.VERDICT_FAIL, reason_code=ab.AUTHORITY_PASSED if ok else ab.AUTHORITY_FAILED,
                               reason="recorded", candidate_digest="sha256:" + hashlib.sha256(content.encode()).hexdigest(),
                               verify_result={"returncode": 0 if ok else 1, "timeout": False, "stderr": "",
                                              "stdout": "ORACLE PASS\n" if ok else (f"ORACLE FAIL [VALUE] helper() returns the wrong value in [{A_FILE}]\n"
                                                                    if shape == "output_names_the_file" else
                                                                    "ORACLE FAIL [TESTS] HelperOracleTest.helper_value: helper() returns the wrong value\n")})

    monkeypatch.setattr(ab, "run_authority_bundle", executor)
    from kriya.workflow import workflow_controller as wc

    stages: List[str] = []
    real_mark = wc.mark_run_stage

    def mark(workspace_path, state, **evidence):   # the run record's lifecycle as the controller marks it (what the desktop's progress follows)
        stages.append(state.value)
        return real_mark(workspace_path, state, **evidence)

    monkeypatch.setattr(wc, "mark_run_stage", mark)
    decisions: List[Tuple[str, str]] = []

    def decide(files, reason):
        decisions.append((stages[-1] if stages else "", reason))
        return True

    def production(cfg):
        cfg.autonomy.requirement_unknown_policy = "block"
        cfg.autonomy.requirement_unverified_policy = "block"

    plan = _plan_claiming(A_FILE, "REQ-1") if shape == "output_names_the_file" else _plan(A_FILE)
    run = run_enforce(tmp_path / "plain", plan=plan, goal=MR_FULL_GOAL, mode="human-in-the-loop",
                      units={"s1": (A_FILE, a_source)}, existing_workspace=a_root, execute_kwargs={}, configure=production,
                      bind_engine=runner._bind("a"), planner_text=_planner_text(A_FILE, "REQ-1", plan), callback=decide)   # pylint: disable=protected-access
    legacy = json.dumps(run.result.legacy_result, default=str)
    # EARLY-REQUIREMENT-ACCEPTANCE-001: the refusal is now caught INSIDE the owning unit (its sole/planned-file owner), while its retry budget
    # remains - the unit's retry gets the refusal and the file the check named (never its output: AUTHORITY-OUTPUT-CONFIDENTIALITY-001) and
    # repairs; the final gate still runs its OWN fresh check.
    assert len(recovery_requests) == 1 and EARLY_HEADER in recovery_requests[0] and RECOVERY_HEADER not in recovery_requests[0], recovery_requests
    assert (f'It names these files of the candidate: ["{A_FILE}"]' if shape == "output_names_the_file"
            else "It names none of the candidate files listed here by path.") in recovery_requests[0], recovery_requests
    assert "helper() returns the wrong value" not in recovery_requests[0] and "HelperOracleTest" not in recovery_requests[0], recovery_requests
    assert far.FINAL_AUTHORITY_REPAIR_ACCEPTED not in legacy, "no final-gate reopen was needed"
    assert judged == ["FAIL", "FAIL", "PASS", "PASS"], judged   # admission (base), early refusal, early pass, the final gate's fresh check
    assert (a_root / A_FILE).read_text() == A_SOURCE, "only the authority-PASSED bytes reach the workspace"
    # APPROVAL-CONSOLIDATION-001 (87980c7): the refused candidate is never shown; the repaired one, after its authority PASS and every gate, is
    # the ONE complete change put to the person - nothing is ever auto-approved
    assert [stage for stage, _reason in decisions] == ["VERIFYING"], decisions
    assert stages == ["PLANNING", "CANDIDATE", "VERIFYING"], stages


@pytest.mark.parametrize("mode, prepared, resumed, allowed", [
    (None, None, False, True),                 # a plain generating run (CLI / desktop launch)
    ("prepare", None, False, True),            # an MR prepare (unchanged)
    (None, None, True, False),                 # a resume never repairs
    ("preflight", {"state": "VERIFIED"}, False, False),
    ("apply", {"state": "READY_TO_APPLY"}, False, False),
])
def test_only_a_generating_run_may_answer_a_failed_final_gate_with_a_repair(mode, prepared, resumed, allowed):
    """Negative control of PLAIN-GENERATE-FINAL-REPAIR-001: preflight, apply (a loaded prepared record) and resume keep the strict refusal."""
    from kriya.workflow.enforce_loop import final_repair_allowed

    assert final_repair_allowed(mode, prepared, resumed=resumed) is allowed

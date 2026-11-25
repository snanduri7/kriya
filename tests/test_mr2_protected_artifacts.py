"""MR-2 decision 4: a promoted upstream candidate artifact is consumed by a downstream contained Maven build from a READ-ONLY mount at its exact GAV
directory, verified before and after every command, never substituted and never replaced by a fallback (kriya/tools/protected_artifacts.py).

The container-level facts (Maven resolves the protected jar from the nested read-only mount; in-container write/rm/touch/mv are refused; a missing
binding fails closed offline and online) were MEASURED by the MR-2 probe on Docker 27.5.1 / maven:3.9-eclipse-temurin-21, 2026-11-25
(~/kriya-brownfield/mr2/EVIDENCE_STEP_B_D.md). These host-side pins prove the validator binds exactly that mount, and refuses everything else."""
import hashlib
import json
import os

import pytest

from kriya.config.config import AutonomyConfig
from kriya.core.state_paths import ENV_STATE_DIR
from kriya.tools import protected_artifacts as pa
from kriya.tools.containment import MountSpec, NullContainmentBackend
from kriya.tools.containment_oci import MAVEN_CACHE_MOUNT
from kriya.tools.process import ProcessController, ProcessResult
from kriya.tools.validate import PolymorphicValidator

GAV_DIR = "org/apache/commons/commons-lang3/3.22.1-SNAPSHOT"


@pytest.fixture(name="state")
def _state(tmp_path, monkeypatch):
    path = tmp_path / "state"
    monkeypatch.setenv(ENV_STATE_DIR, str(path))
    return path


def _store(tmp_path, *, files=None):
    store = tmp_path / "store" / "lang3"
    store.mkdir(parents=True)
    files = files or {"commons-lang3-3.22.1-SNAPSHOT.jar": b"jar-bytes", "commons-lang3-3.22.1-SNAPSHOT.pom": b"<project/>"}
    for name, data in files.items():
        (store / name).write_bytes(data)
    return store, {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def _entry(store_dir, digests, **over):
    entry = {"group_id": "org.apache.commons", "artifact_id": "commons-lang3", "version": "3.22.1-SNAPSHOT", "store": str(store_dir), "files": digests}
    entry.update(over)
    return entry


def _bind(workspace, entries):
    path = workspace / ".kriya" / "control" / "protected_artifacts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(pa.binding_document(entries)), encoding="utf-8")
    return path


def _validator(workspace, backend="oci"):
    cfg = AutonomyConfig(contained_execution_required=True, containment_backend=backend)
    return PolymorphicValidator(str(workspace), original_workspace_path=str(workspace), autonomy_cfg=cfg)


@pytest.mark.parametrize("over, why", [
    ({"group_id": "org..evil"}, "dot-dot group"),
    ({"artifact_id": "../x"}, "path in artifact"),
    ({"version": "1/../../x"}, "path in version"),
    ({"store": "relative/store"}, "relative store"),
    ({"files": {"commons-lang3-3.22.1-SNAPSHOT.jar": "0" * 64}}, "no pom bound"),
    ({"files": {"commons-lang3-3.22.1-SNAPSHOT.jar": "0" * 64, "commons-lang3-3.22.1-SNAPSHOT.pom": "nothex"}}, "bad digest"),
    ({"files": {"../commons-lang3-3.22.1-SNAPSHOT.jar": "0" * 64, "commons-lang3-3.22.1-SNAPSHOT.pom": "0" * 64}}, "path in file name"),
])
def test_an_unsafe_or_incomplete_binding_is_a_typed_refusal(tmp_path, over, why):
    store, digests = _store(tmp_path)
    with pytest.raises(pa.ProtectedArtifactError) as raised:
        pa.parse_binding({"schema": pa.PROTECTED_ARTIFACTS_SCHEMA, "artifacts": [_entry(store, digests, **over)]})
    assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_BINDING_INVALID, why


def test_one_gav_bound_twice_and_a_wrong_schema_are_refused(tmp_path):
    store, digests = _store(tmp_path)
    for document in ({"schema": pa.PROTECTED_ARTIFACTS_SCHEMA, "artifacts": [_entry(store, digests), _entry(store, digests)]},
                     {"schema": "other/1", "artifacts": [_entry(store, digests)]},
                     {"schema": pa.PROTECTED_ARTIFACTS_SCHEMA, "artifacts": []}):
        with pytest.raises(pa.ProtectedArtifactError) as raised:
            pa.parse_binding(document)
        assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_BINDING_INVALID


def test_no_binding_document_means_nothing_is_bound_and_a_symlinked_one_is_refused(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    assert pa.load_protected_artifacts(str(workspace)) == ()
    store, digests = _store(tmp_path)
    real = tmp_path / "elsewhere.json"   # a VALID binding: only the regular-file rule can refuse it through a link
    real.write_text(json.dumps(pa.binding_document([_entry(store, digests)])), encoding="utf-8")
    link = workspace / ".kriya" / "control" / "protected_artifacts.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    with pytest.raises(pa.ProtectedArtifactError) as raised:
        pa.load_protected_artifacts(str(workspace))
    assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_BINDING_INVALID


def test_the_store_must_hold_exactly_the_bound_bytes(tmp_path):
    store, digests = _store(tmp_path)
    (artifact,) = pa.parse_binding(pa.binding_document([_entry(store, digests)]))
    pa.verify_store(artifact)                                   # exact: accepted
    jar = store / "commons-lang3-3.22.1-SNAPSHOT.jar"
    jar.write_bytes(b"substituted")
    with pytest.raises(pa.ProtectedArtifactError) as raised:
        pa.verify_store(artifact)
    assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_DIGEST_MISMATCH
    jar.write_bytes(b"jar-bytes")
    (store / "extra.jar").write_bytes(b"x")
    with pytest.raises(pa.ProtectedArtifactError) as raised:
        pa.verify_store(artifact)
    assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_STORE_INVALID
    (store / "extra.jar").unlink()
    jar.unlink()
    jar.symlink_to(tmp_path / "anything")
    with pytest.raises(pa.ProtectedArtifactError) as raised:
        pa.verify_store(artifact)
    assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_STORE_INVALID


def test_the_validator_mounts_the_store_read_only_at_the_exact_gav_inside_the_scope_maven_repository(tmp_path, state):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    store, digests = _store(tmp_path)
    _bind(workspace, [_entry(store, digests)])
    validator = _validator(workspace)
    with validator.dependency_cache_scope():
        cache = validator._maven_cache_dir()  # pylint: disable=protected-access
        profile, _backend = validator.build_containment_profile_and_backend(dependency_cache_path=cache, dependency_cache_writable=True)
        protected = [m for m in profile.additional_mounts if m.host_path == str(store)]
        assert protected == [MountSpec(host_path=str(store), container_path=f"{MAVEN_CACHE_MOUNT}/{GAV_DIR}", writable=False)]
        assert os.path.isdir(os.path.join(cache, *GAV_DIR.split("/"))), "Kriya creates the nested mount target itself"
        assert profile.dependency_cache_paths == [cache]


@pytest.mark.parametrize("shape", ["plan_sandbox", "execution_copy"])
def test_a_validator_for_a_sandbox_or_copy_of_the_bound_workspace_mounts_that_workspace_binding(tmp_path, state, shape):
    """The binding belongs to the downstream WORKSPACE, not to the tree a gate happens to execute in. MR prepare runs every gate in a plan sandbox
    (PolymorphicValidator(worktree, original_workspace_path=workspace): kriya/workflow/gate_orchestrator.py) and a verification authority runs in
    a declared execution copy; both must build against exactly the bound bytes - never resolve the GAV some other way."""
    from kriya.tools.containment import declare_execution_copy

    workspace, tree = tmp_path / "repo", tmp_path / shape
    workspace.mkdir()
    tree.mkdir()
    store, digests = _store(tmp_path)
    _bind(workspace, [_entry(store, digests)])
    cfg = AutonomyConfig(contained_execution_required=True, containment_backend="oci")
    validator = PolymorphicValidator(str(tree), original_workspace_path=str(workspace), autonomy_cfg=cfg)
    if shape == "execution_copy":
        declare_execution_copy(validator, str(tree))
    with validator.dependency_cache_scope():
        cache = validator._maven_cache_dir()  # pylint: disable=protected-access
        profile, _backend = validator.build_containment_profile_and_backend(dependency_cache_path=cache, dependency_cache_writable=True)
        assert [m for m in profile.additional_mounts if m.host_path == str(store)] == [
            MountSpec(host_path=str(store), container_path=f"{MAVEN_CACHE_MOUNT}/{GAV_DIR}", writable=False)]


def test_without_a_binding_the_profile_is_unchanged(tmp_path, state):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    validator = _validator(workspace)
    with validator.dependency_cache_scope():
        cache = validator._maven_cache_dir()  # pylint: disable=protected-access
        profile, _backend = validator.build_containment_profile_and_backend(dependency_cache_path=cache, dependency_cache_writable=True)
        assert profile.additional_mounts == ()
        assert not os.path.exists(os.path.join(cache, "org"))


def test_a_tampered_store_refuses_the_command_before_it_runs(tmp_path, state, monkeypatch):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    store, digests = _store(tmp_path)
    _bind(workspace, [_entry(store, digests)])
    (store / "commons-lang3-3.22.1-SNAPSHOT.jar").write_bytes(b"substituted")
    monkeypatch.setattr(ProcessController, "run", lambda *a, **k: pytest.fail("a command ran over a tampered protected artifact"))
    validator = _validator(workspace)
    with validator.dependency_cache_scope():
        cache = validator._maven_cache_dir()  # pylint: disable=protected-access
        with pytest.raises(pa.ProtectedArtifactError) as raised:
            validator._run_cmd_with_timeout(["mvn", "-o", "test"], cwd=str(workspace), dependency_cache_path=cache,  # pylint: disable=protected-access
                                            dependency_cache_writable=True)
    assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_DIGEST_MISMATCH


def test_a_store_changed_while_the_command_ran_is_a_typed_stop_and_an_unchanged_one_is_recorded(tmp_path, state, monkeypatch):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    store, digests = _store(tmp_path)
    _bind(workspace, [_entry(store, digests)])
    jar = store / "commons-lang3-3.22.1-SNAPSHOT.jar"
    seen = []

    def run(_self, cmd, **kwargs):
        mounts = kwargs["containment_profile"].additional_mounts
        seen.append([m for m in mounts if not m.writable])
        if "tamper" in cmd:
            jar.write_bytes(b"swapped-mid-run")
        return ProcessResult(returncode=0, stdout="", stderr="", timeout=False)

    monkeypatch.setattr(ProcessController, "run", run)
    validator = _validator(workspace)
    with validator.dependency_cache_scope():
        cache = validator._maven_cache_dir()  # pylint: disable=protected-access
        result = validator._run_cmd_with_timeout(["mvn", "-o", "test"], cwd=str(workspace), dependency_cache_path=cache,  # pylint: disable=protected-access
                                                 dependency_cache_writable=True)
        (artifact,) = pa.load_protected_artifacts(str(workspace))
        assert result["protected_artifacts"] == pa.binding_identity([artifact])
        with pytest.raises(pa.ProtectedArtifactError) as raised:
            validator._run_cmd_with_timeout(["mvn", "-o", "tamper"], cwd=str(workspace), dependency_cache_path=cache,  # pylint: disable=protected-access
                                            dependency_cache_writable=True)
    assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_DIGEST_MISMATCH
    assert len(seen) == 2 and all(len(ro) == 1 and ro[0].host_path == str(store) for ro in seen)


def test_a_non_isolating_backend_or_a_non_maven_layer_is_refused(tmp_path, state, monkeypatch):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    store, digests = _store(tmp_path)
    _bind(workspace, [_entry(store, digests)])
    validator = _validator(workspace)
    with validator.dependency_cache_scope():
        gradle = validator._dependency_cache_dir("gradle")  # pylint: disable=protected-access
        with pytest.raises(pa.ProtectedArtifactError) as raised:
            validator.build_containment_profile_and_backend(dependency_cache_path=gradle, dependency_cache_writable=True)
        assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_TOOL_UNSUPPORTED
        maven = validator._maven_cache_dir()  # pylint: disable=protected-access
        with pytest.raises(pa.ProtectedArtifactError) as raised:
            validator._protected_artifact_mounts(maven, NullContainmentBackend())  # pylint: disable=protected-access
        assert raised.value.reason_code == pa.PROTECTED_ARTIFACT_REQUIRES_ISOLATION

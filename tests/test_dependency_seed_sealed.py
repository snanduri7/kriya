"""SO-1R (MAVEN-DEPENDENCY-SEED-002, owner ruling A 2026-11-26): the sealed base dependency seed's own contract, model- and container-free.

What must hold: a seed carries no mutable SNAPSHOT bytes, no failed-lookup markers and no protected upstream GAV; a link or a special file refuses the
seal; a private head is a byte-verified COPY (a write into it never reaches the seed or a later head); any difference between the seed and what was
sealed - one byte, one extra or missing file, the manifest - is refused and leaves the head empty; a concurrent publisher of the same key loses
cleanly. The real-container proofs (a hostile candidate test, the authority's verify phase) are in tests/test_r3_dependency_cache_poisoning.py.
"""
from __future__ import annotations

import json
import os

import pytest

from kriya.tools import dependency_cache as dc


def _acquired(staging: str) -> str:
    repo = os.path.join(staging, dc.SEED_REPOSITORY)
    files = {
        "junit/junit/4.13.2/junit-4.13.2.jar": b"JAR-BYTES",
        "junit/junit/4.13.2/junit-4.13.2.pom": b"<project/>",
        "junit/junit/4.13.2/_remote.repositories": b"junit-4.13.2.jar>central=\n",
        "org/x/y/1.0-SNAPSHOT/y-1.0-SNAPSHOT.jar": b"MUTABLE",
        "org/x/z/2.0/z-2.0.jar.lastUpdated": b"failed lookup",
        "org/x/z/2.0/resolver-status.properties": b"status",
        "org/apache/commons/commons-lang3/3.22.1/commons-lang3-3.22.1.jar": b"PROTECTED-RELEASE",
    }
    for rel, data in files.items():
        os.makedirs(os.path.dirname(os.path.join(repo, rel)), exist_ok=True)
        with open(os.path.join(repo, rel), "wb") as handle:
            handle.write(data)
    return repo


def _seal(state_root: str, key: str = "k" * 64) -> str:
    staging = dc.staging_directory(state_root)
    _acquired(staging)
    return dc.seal_seed(staging, state_root=state_root, key=key, provenance={"commit": "c" * 40, "acquisitions": [{"exit": 1}]},
                        protected_relpaths=["org/apache/commons/commons-lang3/3.22.1"])


def _files(root: str) -> set:
    return {os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/") for d, _, fs in os.walk(root) for f in fs}


def test_a_sealed_seed_carries_only_immutable_unprotected_base_bytes_and_binds_them(tmp_path):
    seed = _seal(str(tmp_path))
    assert dc.sealed_seed(str(tmp_path), "k" * 64) == seed
    with open(os.path.join(seed, dc.SEED_MANIFEST), encoding="utf-8") as handle:
        manifest = json.load(handle)
    assert set(manifest["files"]) == {"junit/junit/4.13.2/junit-4.13.2.jar", "junit/junit/4.13.2/junit-4.13.2.pom",
                                      "junit/junit/4.13.2/_remote.repositories"}
    assert _files(os.path.join(seed, dc.SEED_REPOSITORY)) == set(manifest["files"]), "nothing outside the manifest stays in the seed"
    assert "org/x/y/1.0-SNAPSHOT" in manifest["stripped"] and "org/apache/commons/commons-lang3/3.22.1" in manifest["stripped"]
    assert manifest["provenance"]["acquisitions"] == [{"exit": 1}], "the acquisition provenance is bound by the seal"
    jar = os.path.join(seed, dc.SEED_REPOSITORY, "junit/junit/4.13.2/junit-4.13.2.jar")
    assert not os.access(jar, os.W_OK), "a sealed seed is read-only"


def test_a_head_is_a_verified_private_copy_a_write_into_it_never_reaches_the_seed_or_the_next_head(tmp_path):
    seed = _seal(str(tmp_path))
    first, second = tmp_path / "head1", tmp_path / "head2"
    first.mkdir()
    second.mkdir()
    assert dc.populate_from_seed(seed, str(first)) == 3
    poisoned = first / "junit/junit/4.13.2/junit-4.13.2.jar"
    poisoned.write_bytes(b"POISONED BY A CANDIDATE TEST")          # the head is writable: R3's private layer
    assert dc.populate_from_seed(seed, str(second)) == 3
    assert (second / "junit/junit/4.13.2/junit-4.13.2.jar").read_bytes() == b"JAR-BYTES", "the next head got the sealed bytes"
    with open(os.path.join(seed, dc.SEED_REPOSITORY, "junit/junit/4.13.2/junit-4.13.2.jar"), "rb") as handle:
        assert handle.read() == b"JAR-BYTES", "the seed is untouched"


@pytest.mark.parametrize("tamper", ["byte", "extra_file", "missing_file", "manifest", "link"])
def test_a_seed_that_differs_from_what_was_sealed_is_refused_and_the_head_stays_empty(tmp_path, tamper):
    seed = _seal(str(tmp_path))
    repo = os.path.join(seed, dc.SEED_REPOSITORY)
    for directory, _, files in os.walk(seed):           # the attacker has host write access to the state root (outside R3's model; detected anyway)
        os.chmod(directory, 0o755)
        for name in files:
            os.chmod(os.path.join(directory, name), 0o644)
    jar = os.path.join(repo, "junit/junit/4.13.2/junit-4.13.2.jar")
    if tamper == "byte":
        with open(jar, "wb") as handle:
            handle.write(b"JAR-BYTEZ")
    elif tamper == "extra_file":
        with open(os.path.join(repo, "junit/junit/4.13.2/evil.jar"), "wb") as handle:
            handle.write(b"x")
    elif tamper == "missing_file":
        os.unlink(jar)
    elif tamper == "manifest":
        with open(os.path.join(seed, dc.SEED_MANIFEST), "ab") as handle:
            handle.write(b" ")
    else:
        os.unlink(jar)
        os.symlink("/etc/hosts", jar)
    head = tmp_path / "head"
    head.mkdir()
    with pytest.raises(dc.SeedIntegrityError):
        dc.populate_from_seed(seed, str(head))
    assert os.listdir(head) == [], "nothing of a refused seed is left in the head"


def test_a_link_in_the_acquired_repository_refuses_the_seal_and_nothing_is_published(tmp_path):
    staging = dc.staging_directory(str(tmp_path))
    repo = _acquired(staging)
    os.symlink("/etc", os.path.join(repo, "junit", "escape"))
    with pytest.raises(dc.SeedIntegrityError):
        dc.seal_seed(staging, state_root=str(tmp_path), key="k" * 64, provenance={})
    assert dc.sealed_seed(str(tmp_path), "k" * 64) is None
    assert not os.path.exists(staging), "the staging copy is removed"


def test_a_concurrent_publisher_of_the_same_key_loses_cleanly_and_the_first_seed_stands(tmp_path):
    first = _seal(str(tmp_path))
    with open(os.path.join(first, dc.SEED_SEALED), encoding="utf-8") as handle:
        sealed = handle.read()
    second = _seal(str(tmp_path))
    assert second == first
    with open(os.path.join(first, dc.SEED_SEALED), encoding="utf-8") as handle:
        assert handle.read() == sealed
    assert [name for name in os.listdir(dc.seeds_directory(str(tmp_path))) if name.startswith(".staging-")] == []


def test_a_scope_whose_seed_fails_verification_refuses_typed_and_never_runs_on_it(tmp_path, monkeypatch):
    """The validator's one consumption point: a seed that does not verify is a typed DEPENDENCY_SEED_INTEGRITY_FAILED refusal of the scope - never
    an empty-head fallback that would hide tampering, never a partial head."""
    from kriya.tools.containment import DEPENDENCY_SEED_INTEGRITY_FAILED, DependencyCacheError
    from kriya.tools.validate import PolymorphicValidator

    seed = _seal(str(tmp_path / "state"))
    for directory, _, files in os.walk(seed):
        os.chmod(directory, 0o755)
        for name in files:
            os.chmod(os.path.join(directory, name), 0o644)
    with open(os.path.join(seed, dc.SEED_REPOSITORY, "junit/junit/4.13.2/junit-4.13.2.jar"), "wb") as handle:
        handle.write(b"TAMPERED")
    project = tmp_path / "project"
    project.mkdir()
    (project / "pom.xml").write_text("<project/>\n")
    validator = PolymorphicValidator(str(project))
    monkeypatch.setattr(validator, "_maven_seed", lambda: seed)
    with validator.dependency_cache_scope():
        with pytest.raises(DependencyCacheError) as refused:
            validator._maven_cache_dir()
    assert refused.value.reason_code == DEPENDENCY_SEED_INTEGRITY_FAILED
    assert validator.dependency_seed_in_use is None


def test_every_seed_attempt_leaves_a_durable_record(tmp_path):
    path = dc.record_seed_attempt(str(tmp_path), "k" * 64, {"outcome": "UNAVAILABLE", "acquisitions": [{"exit": 1}]})
    dc.sweep_legacy_seeds(str(tmp_path))
    with open(path, encoding="utf-8") as handle:
        assert json.load(handle)["outcome"] == "UNAVAILABLE"

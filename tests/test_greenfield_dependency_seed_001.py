"""SO-1R GREENFIELD (owner ruling 4, 2026-12-04): an empty greenfield bootstrap must not permanently disable the Maven dependency seed once a valid POM exists.

MEASURED (Scenario D live-1, run 20261204T101049-a8844365): the committed base stayed Kriya's empty bootstrap tree (4b825dc6) for the whole run, the one seed
attempt failed ("the acquired repository is empty after stripping"), the key stayed failed, and every compile and test gate of s1..s8 re-acquired (~52 s/unit)
although only s1 wrote pom.xml. What must hold now (model- and container-free; the acquisition itself is the unchanged contained seeder):
  * a committed base WITHOUT a root pom.xml derives the seed from the build definition of the tree the gate verifies, keyed by its exact bytes: the same POM
    gives the same key whatever the sources hold; a changed POM (or .mvn file) gives a new key, so a seed never crosses a build-definition change and a failed
    key never disables a later, different POM;
  * the export holds ONLY the build definition plus Kriya's placeholder test class - never candidate source - and a file changed after keying is refused;
  * a committed base WITH a root pom.xml keeps the committed-tree seed and its key byte for byte (no existing seed goes stale);
  * no root pom.xml anywhere: nothing is seeded and nothing is recorded as failed.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from kriya.repository import snapshot
from kriya.repository.bound_tree import BoundTreeError
from kriya.tools import dependency_cache as dc
from kriya.tools import validate as validate_module
from kriya.tools.protected_artifacts import binding_identity
from kriya.tools.validate import PolymorphicValidator


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


def _repo(path, *, committed_pom=False):
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    if committed_pom:
        (path / "pom.xml").write_text("<project>base</project>\n")
        _git(path, "add", "pom.xml")
    _git(path, "commit", "-q", "--allow-empty", "-m", "Kriya: initial commit to enable isolation")
    return path


def _project(root, pom="<project>candidate</project>\n"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "pom.xml").write_text(pom)
    (root / "src" / "main" / "java").mkdir(parents=True, exist_ok=True)
    (root / "src" / "main" / "java" / "Main.java").write_text("class Main {}\n")
    return root


_IDENTITY = SimpleNamespace(language="java", runtime="maven", runtime_version="3.9", containment_image="img", image_digest="sha256:" + "0" * 64)


def _validator(root, monkeypatch, built):
    validator = PolymorphicValidator(str(root))
    validator.toolchain_identity = _IDENTITY
    decision = SimpleNamespace(contained=True, refusal=lambda: None, backend=lambda: "oci")
    monkeypatch.setattr(validator, "external_execution", lambda: decision)
    monkeypatch.setattr(validate_module, "backend_provides_isolation", lambda _backend: True)

    def fake_build(state_root, key, **kwargs):
        built.append((key, kwargs))
        return None
    monkeypatch.setattr(validator, "_build_seed", fake_build)
    return validator


@pytest.fixture(autouse=True)
def _no_failed_keys(monkeypatch):
    monkeypatch.setattr(PolymorphicValidator, "_failed_seed_keys", set())


def test_build_definition_is_every_pom_and_mvn_file_and_nothing_else(tmp_path):
    root = _project(tmp_path / "t")
    (root / "module").mkdir()
    (root / "module" / "pom.xml").write_text("<project>module</project>\n")
    (root / ".mvn").mkdir()
    (root / ".mvn" / "maven.config").write_text("-B\n")
    (root / "target").mkdir()
    (root / "target" / "pom.xml").write_text("build output\n")
    assert sorted(dc.maven_build_definition(str(root))) == [".mvn/maven.config", "module/pom.xml", "pom.xml"]


def test_no_root_pom_or_a_linked_definition_is_nothing_to_derive_from(tmp_path):
    root = tmp_path / "t"
    root.mkdir()
    assert dc.maven_build_definition(str(root)) is None
    (root / "real.xml").write_text("<project/>\n")
    (root / "pom.xml").symlink_to("real.xml")
    assert dc.maven_build_definition(str(root)) is None, "a linked POM is refused, never followed"
    (root / "pom.xml").unlink()
    (root / "pom.xml").write_text("<project/>\n")
    (root / "elsewhere").mkdir()
    (root / ".mvn").symlink_to("elsewhere")
    assert dc.maven_build_definition(str(root)) is None, "a linked .mvn is refused, never followed"


def test_export_holds_only_the_definition_and_the_probe_and_refuses_a_changed_file(tmp_path):
    root = _project(tmp_path / "t")
    (root / "module").mkdir()
    (root / "module" / "pom.xml").write_text("<project>module</project>\n")
    definition = dc.maven_build_definition(str(root))
    export = tmp_path / "export"
    dc.export_build_definition(str(root), definition, str(export))
    present = sorted(os.path.relpath(os.path.join(d, f), export).replace(os.sep, "/") for d, _, fs in os.walk(export) for f in fs)
    assert present == ["module/pom.xml", "module/src/test/java/KriyaSeedProbe.java", "pom.xml", "src/test/java/KriyaSeedProbe.java"], \
        "no candidate source (src/main/java/Main.java) is ever in the seed export"
    (root / "pom.xml").write_text("<project>changed after keying</project>\n")
    with pytest.raises(BoundTreeError):
        dc.export_build_definition(str(root), definition, str(tmp_path / "export2"))


def test_greenfield_seed_is_keyed_by_the_build_definition_and_survives_a_failed_earlier_pom(tmp_path, monkeypatch):
    root = _project(_repo(tmp_path / "ws"))
    built = []
    validator = _validator(root, monkeypatch, built)
    validator._maven_seed()
    first_key, kwargs = built[-1]
    assert kwargs["build_definition"] == dc.maven_build_definition(str(root)) and kwargs["definition_root"] == str(root)
    (root / "src" / "main" / "java" / "Main.java").write_text("class Main { int changed; }\n")
    validator._maven_seed()
    assert built[-1][0] == first_key, "source changes never change the key: the seed is a function of the build definition only"
    PolymorphicValidator._failed_seed_keys.add(first_key)
    calls = len(built)
    validator._maven_seed()
    assert len(built) == calls, "the same failed key is not retried by this process"
    (root / "pom.xml").write_text("<project>candidate with a new dependency</project>\n")
    validator._maven_seed()
    assert len(built) == calls + 1 and built[-1][0] != first_key, "a changed POM is a new key: an earlier failure never disables it"
    (root / ".mvn").mkdir()
    (root / ".mvn" / "maven.config").write_text("-Dx=1\n")
    validator._maven_seed()
    assert built[-1][0] not in (first_key, built[-2][0]), ".mvn is part of the build definition"


def test_greenfield_without_any_pom_seeds_nothing_and_records_no_failure(tmp_path, monkeypatch):
    root = _repo(tmp_path / "ws")
    built = []
    assert _validator(root, monkeypatch, built)._maven_seed() is None
    assert built == [] and PolymorphicValidator._failed_seed_keys == set()


def test_brownfield_keeps_the_committed_tree_seed_and_its_exact_key(tmp_path, monkeypatch):
    root = _repo(tmp_path / "ws", committed_pom=True)
    (root / "pom.xml").write_text("<project>candidate edit</project>\n")
    built = []
    validator = _validator(root, monkeypatch, built)
    validator._maven_seed()
    key, kwargs = built[-1]
    assert kwargs["build_definition"] is None
    commit, tree = snapshot.committed_head(str(root))
    legacy = hashlib.sha256(json.dumps({
        "schema": dc.SEED_SCHEMA, "tree": tree, "toolchain": ["java", "maven", "3.9", "img", "sha256:" + "0" * 64],
        "goal_sets": [list(goals) for goals in PolymorphicValidator._SEED_GOAL_SETS],
        "registry": validate_module.compute_authority_id(tuple(validator.autonomy_cfg.acquisition_registry_hosts), validator.autonomy_cfg.acquisition_registry_mirror),
        "protected": binding_identity(()),
    }, sort_keys=True).encode()).hexdigest()
    assert key == legacy, "an existing brownfield seed key is unchanged byte for byte"


def test_the_greenfield_seed_builder_exports_the_definition_never_the_committed_tree(tmp_path, monkeypatch):
    root = _project(_repo(tmp_path / "ws"))
    validator = PolymorphicValidator(str(root))
    exported = []
    monkeypatch.setattr(snapshot, "export_committed_tree", lambda *a, **k: pytest.fail("the empty committed bootstrap is never exported for a greenfield seed"))

    def capture(source, definition, export):
        exported.append((source, sorted(definition)))
        raise RuntimeError("stop after the export decision")
    monkeypatch.setattr(validate_module, "export_build_definition", capture)
    state = tmp_path / "state"
    definition = dc.maven_build_definition(str(root))
    assert validator._build_seed(str(state), "g" * 64, canonical=str(root), commit="c" * 40, tree="t" * 40, identity=_IDENTITY, protected=(),
                                 build_definition=definition, definition_root=str(root)) is None
    assert exported == [(str(root), ["pom.xml"])]
    records = sorted((state / f"{dc.SEEDS_DIRECTORY}-{dc.SEED_ATTEMPTS}").iterdir())
    record = json.loads(records[-1].read_text())
    assert record["source"] == "build_definition" and record["build_definition"] == definition and record["outcome"] == "UNAVAILABLE"

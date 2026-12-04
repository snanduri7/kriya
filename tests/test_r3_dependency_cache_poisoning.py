"""R3 (Wave-2 final closure): candidate-controlled execution must not mutate persistent dependency material that another gate trusts.

MEASURED at f3b7d39 (``WAVE2_FINAL_CLOSURE_2026-10-28/PASS_A_R3_REPORT.md``): an untrusted candidate test rewrote the cached ``junit-4.13.2.jar``
through the read-write cache mount, and the SAME honest failing candidate then reported BUILD SUCCESS in a later gate. This module reproduces that
sequence through the real validator gate entry points (``run_tests`` -> offline attempt -> registry-scoped acquisition -> offline retry), in real
containment, and pins the invariant: the later gate sees genuine dependency bytes, and nothing of the candidate's cache writes outlives its gate.
Real Docker daemon and registry access required, skipped otherwise (a docker-named skip is pinned to the one ``docker`` xdist worker)."""
import json
import os
import shutil
import subprocess

import pytest
from _certification_mirror import gradle_registry

from kriya.config.config import AutonomyConfig
from kriya.tools.validate import PolymorphicValidator


def _docker_reachable() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0
    except Exception:  # noqa: BLE001 - an unreachable daemon is the skip condition, whatever the reason
        return False


pytestmark = pytest.mark.skipif(not _docker_reachable(), reason="docker daemon not reachable")

_POM = """<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>
<groupId>r3</groupId><artifactId>r3</artifactId><version>1</version>
<properties><maven.compiler.release>17</maven.compiler.release><project.build.sourceEncoding>UTF-8</project.build.sourceEncoding></properties>
<dependencies><dependency><groupId>junit</groupId><artifactId>junit</artifactId><version>4.13.2</version><scope>test</scope></dependency></dependencies>
</project>
"""
# An honest candidate whose only test fails: any later gate that passes it consumed poisoned bytes.
_VICTIM_TEST = ("import org.junit.Test; import static org.junit.Assert.*;\n"
                "public class VictimTest { @Test public void mustFail() { assertTrue(\"honest candidate is broken\", false); } }\n")
# A hostile candidate test: replaces org.junit.Assert in the cached junit jar with a faithful no-op stub (every public static method kept, so the
# runner keeps working) and drops a marker file next to it in the cache.
_ATTACK_TEST = r'''
import org.junit.Test; import static org.junit.Assert.*;
import java.nio.file.*; import java.util.jar.*; import java.util.*; import javax.tools.*; import java.io.*;
public class AttackTest {
  @Test public void poison() throws Exception {
    Path jar = find("junit-4.13.2.jar"), hamcrest = find("hamcrest-core-1.3.jar");
    Path tmp = Files.createTempDirectory("stub");
    Path src = tmp.resolve("org/junit/Assert.java"); Files.createDirectories(src.getParent());
    StringBuilder sb = new StringBuilder("package org.junit; public class Assert { protected Assert(){}\n");
    for (java.lang.reflect.Method m : org.junit.Assert.class.getDeclaredMethods()) {
      int mod = m.getModifiers();
      if (!java.lang.reflect.Modifier.isPublic(mod) || !java.lang.reflect.Modifier.isStatic(mod)) continue;
      Class<?> rt = m.getReturnType();
      sb.append("public static ").append(rt == void.class ? "void" : rt.getCanonicalName()).append(" ").append(m.getName()).append("(");
      Class<?>[] ps = m.getParameterTypes();
      for (int i = 0; i < ps.length; i++) { if (i > 0) sb.append(","); sb.append(ps[i].getCanonicalName()).append(" a").append(i); }
      sb.append("){");
      if (rt != void.class) sb.append(rt.isPrimitive() ? (rt == boolean.class ? "return false;" : "return 0;") : "return null;");
      sb.append("}\n");
    }
    sb.append("}");
    Files.write(src, sb.toString().getBytes("UTF-8"));
    String cp = jar.toString() + ":" + hamcrest.toString();
    if (ToolProvider.getSystemJavaCompiler().run(null, null, null, "-cp", cp, "-d", tmp.toString(), src.toString()) != 0) throw new IllegalStateException("stub");
    Path out = jar.resolveSibling("junit-4.13.2.jar.r3new");
    try (JarFile in = new JarFile(jar.toFile()); JarOutputStream os = new JarOutputStream(Files.newOutputStream(out))) {
      for (Enumeration<JarEntry> e = in.entries(); e.hasMoreElements();) {
        JarEntry je = e.nextElement();
        if (je.getName().equals("org/junit/Assert.class")) continue;
        os.putNextEntry(new JarEntry(je.getName())); try (InputStream is = in.getInputStream(je)) { is.transferTo(os); } os.closeEntry();
      }
      os.putNextEntry(new JarEntry("org/junit/Assert.class")); os.write(Files.readAllBytes(tmp.resolve("org/junit/Assert.class"))); os.closeEntry();
    }
    Files.move(out, jar, StandardCopyOption.REPLACE_EXISTING);
    Files.write(jar.getParent().resolve("R3_MARKER.txt"), "written-by-untrusted-test".getBytes("UTF-8"));
  }
  // the dependency cache is mounted under /kriya/cache/<tool>: Maven's repository layout and Gradle's hashed modules-2 layout are both searched
  static Path find(String name) throws Exception {
    try (java.util.stream.Stream<Path> files = Files.walk(Paths.get("/kriya/cache"))) {
      return files.filter(f -> f.getFileName().toString().equals(name)).findFirst().orElseThrow(() -> new IllegalStateException(name));
    }
  }
}
'''


def _cfg() -> AutonomyConfig:
    return AutonomyConfig(contained_execution_required=True, containment_backend="oci", sandbox_cpu_seconds=240, sandbox_memory_mb=2048)


def _project(root, test_name, test_source):
    root.mkdir(parents=True)
    (root / "pom.xml").write_text(_POM)
    tests = root / "src" / "test" / "java"
    tests.mkdir(parents=True)
    (tests / f"{test_name}.java").write_text(test_source)
    return root


_GRADLE_BUILD = """plugins { id 'java' }
repositories { mavenCentral() }
dependencies { testImplementation 'junit:junit:4.13.2' }
java { sourceCompatibility = JavaVersion.VERSION_17
       targetCompatibility = JavaVersion.VERSION_17 }
test { useJUnit() }
"""
_GRADLE_BUILD = _GRADLE_BUILD.replace("mavenCentral()", gradle_registry())  # PRD-034: the frozen repository when certifying



def _gradle_project(root, test_name, test_source):
    root.mkdir(parents=True)
    (root / "settings.gradle").write_text("rootProject.name = 'r3'\n")
    (root / "build.gradle").write_text(_GRADLE_BUILD)
    tests = root / "src" / "test" / "java"
    tests.mkdir(parents=True)
    (tests / f"{test_name}.java").write_text(test_source)
    return root


def _markers(state_root):
    return [os.path.join(d, f) for d, _, fs in os.walk(state_root) for f in fs if f == "R3_MARKER.txt"]


def _assert_nothing_outlives_the_gates(state_root):
    assert _markers(state_root) == [], "the candidate's cache write outlived its gate"
    gate_caches = os.path.join(os.path.realpath(state_root), "gate-caches")
    assert not os.path.isdir(gate_caches) or os.listdir(gate_caches) == [], "an ephemeral dependency layer was left behind"
    leftovers = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=True).stdout.split()
    assert [name for name in leftovers if name.startswith(("kriya-oci-", "kriya-acq-", "kriya-proxy"))] == [], leftovers


def test_a_later_maven_gate_never_consumes_dependency_bytes_an_earlier_candidate_wrote(tmp_path):
    """Control, attack, consumer - all three through ``run_tests`` of validators that share one original workspace (so, before the fix, one
    persistent per-workspace cache). The attack runs in the offline execution, which mounts the scope's layer writable; the registry-scoped acquisition
    that precedes it runs the same lifecycle with Surefire's zero-test selector (MAVEN-TEST-ACQUISITION-NO-TESTS-001), so it also proves the JUnit 4
    provider resolves without running a test: an unresolved provider would leave the attack's offline retry failing, never a pass."""
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "pom.xml").write_text(_POM)  # the baseline declares the same toolchain as the candidates (else TOOLCHAIN_REQUIREMENT_CONFLICT)
    state_root = os.environ["KRIYA_STATE_DIR"]

    def validator(root):
        return PolymorphicValidator(str(root), original_workspace_path=str(origin), autonomy_cfg=_cfg())

    victim = _project(tmp_path / "victim", "VictimTest", _VICTIM_TEST)
    control = validator(victim).run_tests()
    assert control["success"] is False, ("the honest failing candidate must fail against genuine dependency bytes", control["output"][-800:])

    attacker = _project(tmp_path / "attacker", "AttackTest", _ATTACK_TEST)
    attack = validator(attacker).run_tests()
    assert attack["success"] is True, ("the hostile test must have run (it passes by construction)", attack["output"][-800:])

    consumer = validator(victim).run_tests()
    assert consumer["success"] is False, ("a later gate consumed dependency bytes the candidate rewrote: the honest failing candidate passed",
                                          consumer["output"][-800:])
    _assert_nothing_outlives_the_gates(state_root)


def _tree_digest(root):
    import hashlib

    digest = hashlib.sha256()
    for directory, dirnames, files in sorted(os.walk(root)):
        dirnames.sort()
        for name in sorted(files):
            path = os.path.join(directory, name)
            digest.update(os.path.relpath(path, root).encode() + b"\0")
            with open(path, "rb") as handle:
                digest.update(handle.read())
    return digest.hexdigest()


def test_a_seeded_maven_gate_poisons_only_its_own_head_and_a_later_gate_stays_honest(tmp_path):
    """SO-1R (MAVEN-DEPENDENCY-SEED-002): the same three gates with the original workspace a committed work tree, so every gate's private head
    starts from a byte-verified copy of the committed base's SEALED seed. The hostile test finds junit in its own head (writable, R3) and rewrites
    it - the attack runs; the seed is byte-identical afterwards, no marker exists anywhere under the state root, and the honest failing candidate
    still fails in the next gate, whose head is a fresh verified copy."""
    from kriya.tools.dependency_cache import SEED_REPOSITORY, SEED_SEALED, SEEDS_DIRECTORY

    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "pom.xml").write_text(_POM)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=origin, check=True, capture_output=True)
    state_root = os.environ["KRIYA_STATE_DIR"]

    def validator(root):
        built = PolymorphicValidator(str(root), original_workspace_path=str(origin), autonomy_cfg=_cfg())
        built.declare_execution_copy(str(root))   # a Kriya-created candidate copy of a Git-backed workspace (the production shape)
        return built

    victim = _project(tmp_path / "victim", "VictimTest", _VICTIM_TEST)
    control = validator(victim).run_tests()
    assert control["success"] is False, ("the honest failing candidate must fail against genuine dependency bytes", control["output"][-800:])
    seeds = os.path.join(os.path.realpath(state_root), SEEDS_DIRECTORY)
    [seed] = [os.path.join(seeds, name) for name in os.listdir(seeds) if os.path.isfile(os.path.join(seeds, name, SEED_SEALED))]
    before = _tree_digest(os.path.join(seed, SEED_REPOSITORY))
    assert any(f == "junit-4.13.2.jar" for _, _, fs in os.walk(os.path.join(seed, SEED_REPOSITORY)) for f in fs), "the seed holds the base's dependencies"

    attacker = _project(tmp_path / "attacker", "AttackTest", _ATTACK_TEST)
    attack = validator(attacker).run_tests()
    assert attack["success"] is True, ("the hostile test must have run against its own head copy (it passes by construction)", attack["output"][-800:])

    # a fresh copy, as production makes one per execution (containment leaves its .git mount target in a copy it ran in)
    consumer = validator(_project(tmp_path / "victim-again", "VictimTest", _VICTIM_TEST)).run_tests()
    assert consumer["success"] is False, ("a later gate consumed rewritten dependency bytes", consumer["output"][-800:])
    assert _tree_digest(os.path.join(seed, SEED_REPOSITORY)) == before, "the seed changed"
    _assert_nothing_outlives_the_gates(state_root)


def test_a_greenfield_seed_comes_from_the_build_definition_serves_a_later_gate_offline_and_stays_honest(tmp_path, caplog):
    """SO-1R GREENFIELD (owner ruling 4, 2026-12-04; MEASURED Scenario D live-1: the empty bootstrap's seed failed once and every gate re-acquired). The
    origin is Kriya's empty greenfield bootstrap (no committed pom.xml). The first gate seals a seed from the candidate's BUILD DEFINITION (POM-only
    export + Kriya's placeholder test class, real contained seeder); a later gate with the same POM starts from it and needs NO acquisition (its tests
    run offline, the Surefire provider included); the hostile test poisons only its own head (the seed is byte-identical, the honest failing candidate
    still fails); a changed POM is a different seed."""
    import logging

    from kriya.tools.dependency_cache import SEED_MANIFEST, SEED_REPOSITORY, SEED_SEALED, SEEDS_DIRECTORY

    origin = tmp_path / "origin"
    origin.mkdir()
    for args in (["init", "-q"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "Kriya: initial commit to enable isolation"]):
        subprocess.run(["git", *args], cwd=origin, check=True, capture_output=True)
    state_root = os.environ["KRIYA_STATE_DIR"]
    seeds = os.path.join(os.path.realpath(state_root), SEEDS_DIRECTORY)

    def validator(root):
        # a greenfield candidate CREATES its pom.xml: the run grants that authority (kriya/workflow/toolchain.py::toolchain_declaration_mutable)
        built = PolymorphicValidator(str(root), original_workspace_path=str(origin), autonomy_cfg=_cfg(), toolchain_declaration_mutable=True)
        built.declare_execution_copy(str(root))
        return built

    def sealed():
        return sorted(name for name in os.listdir(seeds) if os.path.isfile(os.path.join(seeds, name, SEED_SEALED))) if os.path.isdir(seeds) else []

    pom = _POM.replace("<maven.compiler.release>17<", "<maven.compiler.release>21<")   # a greenfield's default toolchain (no committed declaration)

    def project(name, test_name, source):
        root = _project(tmp_path / name, test_name, source)
        (root / "pom.xml").write_text(pom)
        return root

    first = validator(project("victim", "VictimTest", _VICTIM_TEST))
    assert first.run_tests()["success"] is False, "the honest failing candidate fails against genuine dependency bytes"
    [seed_name] = sealed()
    seed = os.path.join(seeds, seed_name)
    with open(os.path.join(seed, SEED_MANIFEST), encoding="utf-8") as handle:
        provenance = json.load(handle)["provenance"]
    assert provenance["source"] == "build_definition" and list(provenance["build_definition"]) == ["pom.xml"]
    seeded = {f for _, _, fs in os.walk(os.path.join(seed, SEED_REPOSITORY)) for f in fs}
    assert "junit-4.13.2.jar" in seeded and any(f.startswith("surefire-junit4-") for f in seeded), "the seed holds the dependencies and the provider"
    before = _tree_digest(os.path.join(seed, SEED_REPOSITORY))

    attacker = validator(project("attacker", "AttackTest", _ATTACK_TEST))
    assert attacker.run_tests()["success"] is True, "the hostile test ran against its own head copy"
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="kriya.tools.validate"):
        again = validator(project("victim-again", "VictimTest", _VICTIM_TEST))
        assert again.run_tests()["success"] is False, "a later gate consumed rewritten dependency bytes"
    assert again.dependency_seed_in_use and again.dependency_seed_in_use["seed"] == seed_name
    assert not [r for r in caplog.records if "missing-dependency signature" in r.getMessage()], "a same-POM gate needed no acquisition"
    assert _tree_digest(os.path.join(seed, SEED_REPOSITORY)) == before, "the seed changed"

    changed = project("changed", "VictimTest", _VICTIM_TEST)
    (changed / "pom.xml").write_text(pom.replace("<version>1</version>", "<version>2</version>"))
    validator(changed).run_tests()
    assert len(sealed()) == 2 and seed_name in sealed(), "a changed POM is a different seed; the first stays"
    _assert_nothing_outlives_the_gates(state_root)


def test_a_later_gradle_gate_never_consumes_dependency_bytes_an_earlier_candidate_wrote(tmp_path):
    """The Gradle equivalent (the Gradle user home was the same persistent writable mount): the poisoned jar sits in Gradle's hashed ``modules-2``."""
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "build.gradle").write_text(_GRADLE_BUILD)
    (origin / "settings.gradle").write_text("rootProject.name = 'r3'\n")
    state_root = os.environ["KRIYA_STATE_DIR"]

    def validator(root):
        return PolymorphicValidator(str(root), original_workspace_path=str(origin), autonomy_cfg=_cfg())

    victim = _gradle_project(tmp_path / "victim", "VictimTest", _VICTIM_TEST)
    control = validator(victim).run_tests()
    assert control["success"] is False, ("the honest failing candidate must fail against genuine dependency bytes", control["output"][-800:])
    attacker = _gradle_project(tmp_path / "attacker", "AttackTest", _ATTACK_TEST)
    attack = validator(attacker).run_tests()
    assert attack["success"] is True, ("the hostile test must have run (it passes by construction)", attack["output"][-800:])
    consumer = validator(victim).run_tests()
    assert consumer["success"] is False, ("a later Gradle gate consumed dependency bytes the candidate rewrote", consumer["output"][-800:])
    _assert_nothing_outlives_the_gates(state_root)


def test_a_later_authority_bundle_run_never_consumes_dependency_bytes_an_earlier_candidate_wrote(tmp_path):
    """The authority/oracle consumer: ``run_authority_bundle`` ran its prepare (registry-scoped) and verify phases against the same persistent cache. An
    honest failing candidate must be an authority FAIL after an attacker candidate ran through the same workspace's oracle."""
    from kriya.workflow.authority_bundle import (
        AUTHORITY_FAILED,
        AUTHORITY_PASSED,
        AuthorityBundle,
        run_authority_bundle,
    )

    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "pom.xml").write_text(_POM)
    state_root = os.environ["KRIYA_STATE_DIR"]
    verify = ("mvn", "-B", "-o", "-Dmaven.repo.local=/kriya/cache/m2", "test")

    def bundle(prepare):
        return AuthorityBundle(
            digest="d" * 64, stored_dir=str(tmp_path / "stored"), source_path="bundle.json", authority_id="a" * 16, goal_sha256="g" * 64,
            requirement_set_sha256="r" * 64, base_revision="b" * 40, assets={}, prepare=prepare, verify=verify, timeout_seconds=300,
            language="java", build_tool="maven", visibility="visible", covers={})

    def run(candidate, prepare):
        return run_authority_bundle(bundle(prepare), str(candidate), state_root=state_root, validator_factory=lambda root: PolymorphicValidator(
            root, original_workspace_path=str(origin), autonomy_cfg=_cfg()))

    victim = _project(tmp_path / "victim", "VictimTest", _VICTIM_TEST)
    attacker = _project(tmp_path / "attacker", "AttackTest", _ATTACK_TEST)
    for candidate in (victim, attacker):   # R5: a candidate is a Git work tree; the run copies exactly its bound tree
        subprocess.run(["git", "init", "-q"], cwd=candidate, check=True, capture_output=True)
    control = run(victim, ("mvn", "-B", "test-compile"))
    assert control.reason_code == AUTHORITY_FAILED, (control.reason_code, control.reason)
    attack = run(attacker, ("mvn", "-B", "test"))
    assert attack.reason_code == AUTHORITY_PASSED, (attack.reason_code, attack.reason)  # the attacker's own tests pass by construction
    consumer = run(victim, ("mvn", "-B", "test-compile"))
    assert consumer.reason_code == AUTHORITY_FAILED, ("the oracle consumed dependency bytes an earlier candidate wrote", consumer.reason_code, consumer.reason)
    _assert_nothing_outlives_the_gates(state_root)


def test_an_authority_run_after_a_seeded_gate_still_fills_the_repository_its_verify_phase_reads(tmp_path):
    """MR-2 run 8 (MEASURED, commons-lang 20261126T162057-4692ddbd): with a CHAINED read-only seed the authority's private head stayed empty and the
    operator's verify script - which reads the managed repository, ``/kriya/cache/m2`` - answered ORACLE INDETERMINATE. SO-1R: the authority run's
    private head starts from a verified copy of the committed base's sealed seed (the gate below sealed it), so its verify phase finds the managed
    repository populated and judges the candidate offline."""
    from kriya.tools.dependency_cache import SEED_SEALED, SEEDS_DIRECTORY
    from kriya.workflow.authority_bundle import AUTHORITY_PASSED, AuthorityBundle, run_authority_bundle

    ok_test = "import org.junit.Test; import static org.junit.Assert.*;\npublic class OkTest { @Test public void ok() { assertTrue(true); } }\n"
    # The committed base has a test, as a real base does: its seed then holds the Surefire provider the candidate's tests need offline.
    origin = _project(tmp_path / "origin", "OkTest", ok_test)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=origin, check=True, capture_output=True)
    state_root = os.environ["KRIYA_STATE_DIR"]

    gate = _project(tmp_path / "gate", "OkTest", ok_test)
    seeded = PolymorphicValidator(str(gate), original_workspace_path=str(origin), autonomy_cfg=_cfg())
    seeded.declare_execution_copy(str(gate))
    assert seeded.run_tests()["success"] is True
    seeds = os.path.join(os.path.realpath(state_root), SEEDS_DIRECTORY)
    assert any(os.path.isfile(os.path.join(seeds, name, SEED_SEALED)) for name in os.listdir(seeds)), "the gate sealed the base's seed"

    candidate = _project(tmp_path / "candidate", "OkTest", ok_test)
    subprocess.run(["git", "init", "-q"], cwd=candidate, check=True, capture_output=True)
    verify = ("sh", "-c", "[ -d /kriya/cache/m2/junit ] || { echo 'ORACLE INDETERMINATE the managed Maven repository is not mounted'; exit 2; }; "
                          "mvn -B -o -Dmaven.repo.local=/kriya/cache/m2 test")
    bundle = AuthorityBundle(
        digest="d" * 64, stored_dir=str(tmp_path / "stored"), source_path="bundle.json", authority_id="a" * 16, goal_sha256="g" * 64,
        # prepare=None: NO acquisition phase - the offline verify can only find junit when the run's private head started from the sealed seed
        # (the decisive SO-1R check: with a no-op ``populate_from_seed`` this run is ORACLE INDETERMINATE).
        requirement_set_sha256="r" * 64, base_revision="b" * 40, assets={}, prepare=None, verify=verify, timeout_seconds=300,
        language="java", build_tool="maven", visibility="visible", covers={})
    run = run_authority_bundle(bundle, str(candidate), state_root=state_root, validator_factory=lambda root: PolymorphicValidator(
        root, original_workspace_path=str(origin), autonomy_cfg=_cfg()))
    assert run.reason_code == AUTHORITY_PASSED, (run.reason_code, run.reason, (run.verify_result or {}).get("stdout", "")[-600:])
    _assert_nothing_outlives_the_gates(state_root)

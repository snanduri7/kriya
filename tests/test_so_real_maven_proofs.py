"""SO integration proofs on REAL Maven in real containment (owner GO 2026-11-26), model-free.

1. The real Commons Text base (MR-2 fixture 5076f720) consuming the protected Commons Lang candidate artifact of MR-2 run 9: the committed base's
   sealed dependency seed is built once and is complete for a test gate (the gate runs with NO acquisition); the protected GAV is never in the
   seed; the test classpath holds exactly the protected JAR's bytes; a candidate test that writes into its own dependency head contaminates
   neither the seed nor the next gate; the protected JAR cannot be written, deleted, renamed or renamed over in the container, and a candidate
   that plants a timestamped snapshot beside it is refused typed (MAVEN-PACKAGE-PROTECTED-GAV-001); `clean package` is no longer excluded.
2. A real Surefire regression through ``suite_attribution.FinalRegressionRunner`` (the PRE baseline of the untouched workspace, the final
   candidate's suite, the JVM per-test detail) and the candidate-prefix owner proof: the unit whose accepted work first reproduces the regression
   is the owner; a regression no prefix reproduces proves no owner although its stack trace names another unit's planned class.

Real Docker required (docker-named skip: pinned to the one ``docker`` xdist worker); proof 1 also needs the local MR-2 fixture (skipped without it).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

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

MR2 = Path(os.environ.get("KRIYA_MR2_FIXTURE", os.path.expanduser("~/kriya-brownfield/mr2")))
TEXT_SOURCE, TEXT_BASE = MR2 / "src" / "text", "5076f720345747bcf6ede10cafe82b71d82f9260"
RUN9_BINDING = MR2 / "stepG" / "run9" / "ws" / "text" / ".kriya" / "control" / "protected_artifacts.json"
LANG_GAV_RELPATH = "org/apache/commons/commons-lang3/3.22.1-SNAPSHOT"


def _cfg() -> AutonomyConfig:
    return AutonomyConfig(contained_execution_required=True, containment_backend="oci", sandbox_cpu_seconds=900, sandbox_memory_mb=4096)


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _tree_digest(root) -> str:
    digest = hashlib.sha256()
    for directory, dirnames, files in sorted(os.walk(root)):
        dirnames.sort()
        for name in sorted(files):
            path = os.path.join(directory, name)
            digest.update(os.path.relpath(path, root).encode() + b"\0" + Path(path).read_bytes())
    return digest.hexdigest()


def _copy(origin, destination):
    from kriya.repository.bound_tree import copy_bound_tree

    copy_bound_tree(str(origin), str(destination))
    return destination


def _gate(origin, tree, test_class):
    validator = PolymorphicValidator(str(tree), original_workspace_path=str(origin), autonomy_cfg=_cfg())
    validator.declare_execution_copy(str(tree))   # a Kriya-created candidate copy of a Git-backed workspace (the production shape)
    return validator, validator.run_tests(target_test=test_class)


_PROBE = """/*
 * Licensed to the Apache Software Foundation (ASF) under one or more
 * contributor license agreements.  See the NOTICE file distributed with
 * this work for additional information regarding copyright ownership.
 * The ASF licenses this file to You under the Apache License, Version 2.0
 * (the "License"); you may not use this file except in compliance with
 * the License.  You may obtain a copy of the License at
 *
 *      https://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
package org.apache.commons.text;

import static org.junit.jupiter.api.Assertions.*;
import java.nio.file.*;
import java.security.MessageDigest;
import org.junit.jupiter.api.Test;

public class KriyaSeedProbeTest {
    @Test
    public void theClasspathHoldsTheProtectedJarAndTheCandidateCannotReachBeyondItsOwnHead() throws Exception {
        Path jar = Paths.get(org.apache.commons.lang3.StringUtils.class.getProtectionDomain().getCodeSource().getLocation().toURI());
        byte[] digest = MessageDigest.getInstance("SHA-256").digest(Files.readAllBytes(jar));
        StringBuilder hex = new StringBuilder();
        for (byte b : digest) hex.append(String.format("%02x", b));
        assertEquals("@JAR_SHA@", hex.toString(), "the classpath's commons-lang3 is not the protected candidate: " + jar);
        Path marker = Paths.get("/kriya/cache/m2/org/apache/commons/commons-text/KRIYA_CANDIDATE_MARKER.txt");
        assertFalse(Files.exists(marker), "a later gate sees a file an earlier candidate wrote into its dependency head");
        Files.createDirectories(marker.getParent());
        Files.write(marker, "written-by-a-candidate".getBytes("UTF-8"));
        // MAVEN-PACKAGE-PROTECTED-GAV-001: the GAV directory accepts the resolver's bookkeeping, the bound bytes themselves stay immutable.
        assertThrows(Exception.class, () -> Files.write(jar, new byte[]{1}), "the protected jar must not be writable");
        assertThrows(Exception.class, () -> Files.delete(jar), "the protected jar must not be deletable");
        assertThrows(Exception.class, () -> Files.move(jar, jar.resolveSibling("moved.jar")), "the protected jar must not be renamable");
        assertThrows(Exception.class, () -> Files.move(jar.resolveSibling("commons-lang3-3.22.1-SNAPSHOT.pom"), jar,
                     StandardCopyOption.REPLACE_EXISTING), "the protected jar must not be replaceable by a rename over it");
    }
}
"""

# A candidate that plants a timestamped snapshot beside the protected bytes (a file a later resolution could select): the gate's result is refused.
_PLANT = _PROBE.replace("KriyaSeedProbeTest", "KriyaPlantProbeTest").replace(
    "        Path marker =", "        Files.write(jar.resolveSibling(\"commons-lang3-3.22.1-20990101.000000-1.jar\"), new byte[]{1});\n        Path marker =")


@pytest.mark.skipif(not (TEXT_SOURCE / ".git").exists() or not RUN9_BINDING.is_file(), reason="the local MR-2 fixture is not present")
def test_the_real_commons_text_seed_is_complete_excludes_the_protected_lang_gav_and_binds_its_exact_bytes(tmp_path):
    from kriya.tools import protected_artifacts as pa
    from kriya.tools.dependency_cache import SEED_ATTEMPTS, SEED_REPOSITORY, SEED_SEALED, SEEDS_DIRECTORY

    run9 = json.loads(RUN9_BINDING.read_text())["artifacts"][0]
    store = tmp_path / "store" / Path(run9["store"]).name
    store.mkdir(parents=True)
    for name, digest in run9["files"].items():
        shutil.copy2(Path(run9["store"]) / name, store / name)
        assert _sha(store / name) == digest, f"run 9's recorded {name} no longer has its recorded digest"
    origin = tmp_path / "text"
    _git(tmp_path, "clone", "-q", "--no-hardlinks", str(TEXT_SOURCE), str(origin))
    _git(origin, "checkout", "-q", "--detach", TEXT_BASE)
    binding = origin / ".kriya" / "control" / "protected_artifacts.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps(pa.binding_document([{**{k: run9[k] for k in ("group_id", "artifact_id", "version", "files")},
                                                         "store": str(store)}])))
    jar_sha = run9["files"]["commons-lang3-3.22.1-SNAPSHOT.jar"]
    state_root = os.path.realpath(os.environ["KRIYA_STATE_DIR"])

    # Gate 1 builds and seals the committed base's seed, then runs the probe from a verified copy of it: no acquisition.
    first = _copy(origin, tmp_path / "c1")
    (first / "src/test/java/org/apache/commons/text/KriyaSeedProbeTest.java").write_text(_PROBE.replace("@JAR_SHA@", jar_sha))
    validator, result = _gate(origin, first, "KriyaSeedProbeTest")
    assert result["success"] is True, result["output"][-3000:]
    assert "Tests run: 1, Failures: 0, Errors: 0" in result["output"], result["output"][-1500:]
    assert validator.dependency_seed_in_use and validator.dependency_seed_in_use["files"] > 100, validator.dependency_seed_in_use
    assert "acquisition_evidence" not in result, f"the seeded gate acquired: {result.get('acquisition_evidence')}"
    seeds = os.path.join(state_root, SEEDS_DIRECTORY)
    [seed] = [os.path.join(seeds, n) for n in os.listdir(seeds) if os.path.isfile(os.path.join(seeds, n, SEED_SEALED))]
    repository = os.path.join(seed, SEED_REPOSITORY)
    assert not os.path.lexists(os.path.join(repository, *LANG_GAV_RELPATH.split("/"))), "the protected GAV is in the seed"
    leaked = [os.path.join(d, n) for d, ds, fs in os.walk(repository) for n in ds + fs if n.endswith(("-SNAPSHOT", ".lastUpdated"))]
    assert leaked == [], f"mutable or failed-lookup material in the seed: {leaked[:5]}"
    attempts = os.path.join(state_root, SEEDS_DIRECTORY + "-" + SEED_ATTEMPTS)
    records = [json.loads(Path(attempts, n).read_text()) for n in os.listdir(attempts)]
    assert [r["commit"] for r in records if r.get("key") == os.path.basename(seed)] == [TEXT_BASE], records
    sealed = _tree_digest(repository)
    # MAVEN-PACKAGE-PROTECTED-GAV-001 (original symptom): `clean package` completes against the protected Lang GAV, so no goal set is excluded.
    assert [r["excluded_goal_sets"] for r in records if r.get("key") == os.path.basename(seed)] == [[]], records

    # Gate 2, a fresh copy: the marker gate 1's candidate wrote into ITS head is not here (the probe asserts it), the seed is unchanged.
    second = _copy(origin, tmp_path / "c2")
    (second / "src/test/java/org/apache/commons/text/KriyaSeedProbeTest.java").write_text(_PROBE.replace("@JAR_SHA@", jar_sha))
    validator, result = _gate(origin, second, "KriyaSeedProbeTest")
    assert result["success"] is True, ("a later gate consumed what an earlier candidate wrote", result["output"][-3000:])
    assert "acquisition_evidence" not in result
    assert _tree_digest(repository) == sealed, "a candidate changed the sealed seed"
    assert all(_sha(store / n) == d for n, d in run9["files"].items()), "the protected store changed"
    markers = [os.path.join(d, f) for d, _, fs in os.walk(state_root) for f in fs if f in ("KRIYA_CANDIDATE_MARKER.txt", "KRIYA_POISON.txt")]
    assert markers == [], f"a candidate's dependency write outlived its gate: {markers}"

    # A candidate that plants a timestamped snapshot beside the protected bytes: its gate is refused typed, never a result.
    planted = _copy(origin, tmp_path / "c4")
    (planted / "src/test/java/org/apache/commons/text/KriyaPlantProbeTest.java").write_text(_PLANT.replace("@JAR_SHA@", jar_sha))
    with pytest.raises(pa.ProtectedArtifactError) as refused:
        _gate(origin, planted, "KriyaPlantProbeTest")
    assert refused.value.reason_code == pa.PROTECTED_ARTIFACT_DIRECTORY_TAMPERED and "20990101" in str(refused.value), refused.value
    assert all(_sha(store / n) == d for n, d in run9["files"].items()), "the protected store changed"

    # Negative control: the binding names other bytes - the gate refuses typed and never runs on the substituted artifact.
    tampered = json.loads(binding.read_text())
    tampered["artifacts"][0]["files"]["commons-lang3-3.22.1-SNAPSHOT.jar"] = "0" * 64
    binding.write_text(json.dumps(tampered))
    with pytest.raises(pa.ProtectedArtifactError) as refused:
        _gate(origin, _copy(origin, tmp_path / "c3"), "StringSubstitutorTest")
    assert refused.value.reason_code == pa.PROTECTED_ARTIFACT_DIGEST_MISMATCH, refused.value


_POM = """<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>
<groupId>so</groupId><artifactId>so</artifactId><version>1</version>
<properties><maven.compiler.release>17</maven.compiler.release><project.build.sourceEncoding>UTF-8</project.build.sourceEncoding></properties>
<dependencies><dependency><groupId>junit</groupId><artifactId>junit</artifactId><version>4.13.2</version><scope>test</scope></dependency></dependencies>
</project>
"""
A, B, C = "src/main/java/p/A.java", "src/main/java/p/B.java", "src/main/java/p/C.java"
BASE = {
    A: "package p; public class A { public static int one() { return 1; } }\n",
    B: "package p; public class B { public static int two() { return 2; } public static int viaC() { return C.three(); } }\n",
    C: "package p; public class C { public static int three() { return 3; } }\n",
    "src/test/java/p/ATest.java": "package p; import org.junit.Test; import static org.junit.Assert.*;\n"
                                  "public class ATest { @Test public void one() { assertEquals(1, A.one()); } }\n",
    "src/test/java/p/BTest.java": "package p; import org.junit.Test; import static org.junit.Assert.*;\n"
                                  "public class BTest { @Test public void two() { assertEquals(2, B.two()); }\n"
                                  "  @Test public void viaC() { assertEquals(3, B.viaC()); } }\n",
}
A_UNIT = "package p; public class A { public static int one() { return 1; } public static int extra() { return 7; } }\n"
B_BROKEN = "package p; public class B { public static int two() { return 22; } public static int viaC() { return C.three(); } }\n"
B_FINE = "package p; public class B { public static int two() { return 2; } public static int viaC() { return C.three(); } public static int x() { return 0; } }\n"
C_THROWS = "package p; public class C { public static int three() { throw new IllegalStateException(\"kriya-interaction\"); } }\n"


def _maven_plan():
    from kriya.workflow.plan_schema import EngineeringPlan

    return EngineeringPlan.model_validate({
        "plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "x"}], "acceptance_criteria": [],
        "subtasks": [{"id": unit, "description": f"edit {path}", "execution_method": "model", "requirement_ids": ["REQ-1"], "provides": [unit],
                      "relevant_global_invariant_ids": ["gi1"], "verification": [{"type": "tool", "tool_name": "test", "description": "test"}],
                      "planned_files": [{"path": path, "action": "modify"}]} for unit, path in (("s1", A), ("s2", B))],
    })


def _write(root, files):
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def _entry(path, text):
    return {"digest": "d", "files": [{"path": path, "content": text, "mode": None, "expected_base_revision": "r", "expected_base_exists": True}]}


def test_a_real_surefire_regression_is_owned_only_by_the_unit_whose_accepted_work_first_reproduces_it(tmp_path):
    from kriya.workflow import final_regression as freg
    from kriya.workflow.suite_attribution import FinalRegressionRunner

    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "pom.xml").write_text(_POM)
    _write(origin, BASE)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"]):
        _git(origin, *args)
    plan = _maven_plan()

    def final_candidate(name, files):
        candidate = tmp_path / name
        _git(tmp_path, "clone", "-q", str(origin), str(candidate))   # a Git work tree, like the plan sandbox
        _write(candidate, files)
        return candidate

    def judge(candidate, accepted):
        runner = FinalRegressionRunner(workspace_path=str(origin), candidate_path=str(candidate), config=SimpleNamespace(autonomy=_cfg()),
                                       goal="g", run_id=candidate.name)
        regression = asyncio.run(runner.run())
        prefixes, why = freg.prefix_units(plan, ["s1", "s2"], accepted)
        assert why == "", why
        owner, trail = asyncio.run(runner.attribute_by_prefix(prefixes, regression.confirmed_tests))
        return regression, owner, trail

    # s1 adds a method to A (harmless), s2 breaks B.two(): the real suite regresses BTest; the JVM detail reaches the evidence; s2 is PROVEN.
    accepted = {"s1": _entry(A, A_UNIT), "s2": _entry(B, B_BROKEN)}
    regression, owner, trail = judge(final_candidate("broken", {A: A_UNIT, B: B_BROKEN}), accepted)
    assert regression.reason_code == freg.FINAL_REGRESSION_BLOCKING and regression.actionable, (regression.gap, regression.evidence[-1500:])
    assert [t for t in regression.confirmed_tests if "BTest" in t and "two" in t] == list(regression.confirmed_tests), regression.confirmed_tests
    assert "expected:<2> but was:<22>" in regression.evidence, f"the Surefire failure detail is missing: {regression.evidence[-1500:]}"
    assert freg.attribute_compile_owners(plan, regression.compile_files) == [], "a runtime regression has no compiler evidence"
    assert owner == "s2", trail
    assert [t["unit"] for t in trail] == ["s1", "s2"] and trail[0]["reproduced"] == [] and trail[1]["reproduced"], trail

    # The final candidate also changed C (no unit's accepted work holds it): BTest.viaC fails THROUGH B (s2's planned class is on the failing
    # path), but no prefix reproduces it - nothing is proven, no owner (the controller's typed FINAL_REGRESSION_OWNER_UNKNOWN).
    accepted = {"s1": _entry(A, A_UNIT), "s2": _entry(B, B_FINE)}
    regression, owner, trail = judge(final_candidate("interaction", {A: A_UNIT, B: B_FINE, C: C_THROWS}), accepted)
    assert regression.reason_code == freg.FINAL_REGRESSION_BLOCKING, (regression.gap, regression.evidence[-1500:])
    assert any("viaC" in t for t in regression.confirmed_tests), regression.confirmed_tests
    assert "IllegalStateException: kriya-interaction" in regression.evidence, regression.evidence[-1500:]
    assert owner is None and [t["reproduced"] for t in trail] == [[], []], trail

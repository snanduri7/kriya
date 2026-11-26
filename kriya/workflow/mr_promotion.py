"""MR-2: the contained Maven promotion builder (the ``ArtifactBuilder`` port of kriya/application/mr_coordinator.py, which wires it).

It produces the upstream repository's EXACT candidate artifact for the downstream's protected dependency (MR-2 step D) and nothing else. Every
mechanism is an existing owner's:

* the source is the declared base commit's tracked tree, exported through the acceptance oracle's git seam (``BaseTree`` + ``export_base``, which
  refuses repository content filters) into an ephemeral Kriya-owned unit under the state root, then overlaid with the candidate text the prepared
  subject binds (``mr_prepare.candidate_overlay``); the exported file set must be exactly the base tree's;
* the build is the validator's contained Maven runner (``_run_maven_cmd``: offline, one registry-scoped acquisition on a missing dependency, offline
  again) inside the validator's own R3 dependency-cache scope, under the configured containment backend - no second Docker runner, no persistent
  cache, no host process;
* the copy is declared by its creator (``declare_execution_copy``, D2 S3); the export is staged like the acceptance oracle's (state root, removed after).

``package -DskipTests`` PRODUCES the artifact; it is never verification evidence (each repository's own enforce run verifies). The declared GAV is
checked against the project POM BEFORE anything is launched; after the build the exact ``target/<artifactId>-<version>.jar`` must exist, carry the
same GAV in its Maven descriptor and embed the returned POM byte for byte, and the overlaid sources and POM must be unchanged. Anything else is a
typed refusal (``PromotionBuildRefused``: the coordinator records it as the change's failure); nothing is substituted.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import uuid
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Tuple

from kriya.config.environment import KRIYA_DIRECTORY_NAME

MR_PROMOTION_INPUT_INVALID = "MR_PROMOTION_INPUT_INVALID"     # the source is not exactly base commit + candidate (export, overlay path, checkout, inputs changed)
MR_PROMOTION_GAV_MISMATCH = "MR_PROMOTION_GAV_MISMATCH"       # the project POM does not declare exactly the manifest's GAV (checked before any launch)
MR_PROMOTION_BUILD_FAILED = "MR_PROMOTION_BUILD_FAILED"       # the contained `mvn package -DskipTests` did not succeed
MR_PROMOTION_OUTPUT_INVALID = "MR_PROMOTION_OUTPUT_INVALID"   # missing / mismatched / substituted jar or pom
PROMOTION_REASON_CODES = frozenset({MR_PROMOTION_INPUT_INVALID, MR_PROMOTION_GAV_MISMATCH, MR_PROMOTION_BUILD_FAILED, MR_PROMOTION_OUTPUT_INVALID})
_STAGING_DIR = "mr_promotion_builds"


class PromotionBuildRefused(Exception):
    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class Coordinates(Protocol):
    group_id: str
    artifact_id: str
    version: str

PACKAGE_GOALS = ("package", "-DskipTests")
DEFAULT_PHASE_TIMEOUT_SECONDS = 1200      # per Maven phase (offline / acquisition / offline); host cold `install -DskipTests` of the fixture took 108 s
_CONTROL_TOP = frozenset({".git", KRIYA_DIRECTORY_NAME})


def _refuse(code: str, detail: str) -> PromotionBuildRefused:
    return PromotionBuildRefused(code, detail)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _local(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def declared_gav(pom_path: str) -> Tuple[str, str, str, str]:
    """(groupId, artifactId, version, packaging) as Maven reads them from ONE pom: groupId/version fall back to ``<parent>``, packaging defaults to
    ``jar``. A property-valued coordinate is not resolved here (it is refused by the caller), never guessed."""
    root = ET.parse(pom_path).getroot()
    fields = {_local(child): (child.text or "").strip() for child in root}
    parent = next((child for child in root if _local(child) == "parent"), None)
    inherited = {_local(child): (child.text or "").strip() for child in parent} if parent is not None else {}
    return (fields.get("groupId") or inherited.get("groupId", ""), fields.get("artifactId", ""),
            fields.get("version") or inherited.get("version", ""), fields.get("packaging") or "jar")


def _check_overlay(overlay: Mapping[str, str]) -> None:
    for path, text in overlay.items():
        parts = path.split("/") if isinstance(path, str) else []
        if (not parts or not path or path.startswith("/") or "\\" in path or any(p in ("", ".", "..") for p in parts) or parts[0] in _CONTROL_TOP
                or not isinstance(text, str)):
            raise _refuse(MR_PROMOTION_INPUT_INVALID, f"overlay path {path!r} is not a plain repository-relative file path with text content")


def _write_overlay(export: str, overlay: Mapping[str, str]) -> None:
    """Each candidate file at its path inside the export; never through a link the base tree holds (a link could point outside the export)."""
    for path, text in sorted(overlay.items()):
        current = export
        for part in path.split("/"):
            current = os.path.join(current, part)
            if os.path.islink(current):
                raise _refuse(MR_PROMOTION_INPUT_INVALID, f"overlay path {path!r} passes through a symbolic link in the base tree")
        os.makedirs(os.path.dirname(current), exist_ok=True)
        with open(current, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)


def _exported_files(export: str) -> set:
    found = set()
    for current, dirs, names in os.walk(export):
        found.update(os.path.relpath(os.path.join(current, name), export).replace(os.sep, "/") for name in names)
        found.update(os.path.relpath(os.path.join(current, d), export).replace(os.sep, "/") for d in dirs if os.path.islink(os.path.join(current, d)))
    return found


def _descriptor(jar: str, group: str, artifact: str) -> Tuple[Dict[str, str], bytes]:
    """The jar's Maven descriptor: (pom.properties key -> value, embedded pom.xml bytes). Missing entries are an output refusal."""
    base = f"META-INF/maven/{group}/{artifact}/"
    try:
        with zipfile.ZipFile(jar) as archive:
            properties = archive.read(base + "pom.properties").decode("utf-8")
            pom = archive.read(base + "pom.xml")
    except (KeyError, OSError, zipfile.BadZipFile, UnicodeDecodeError) as error:
        raise _refuse(MR_PROMOTION_OUTPUT_INVALID, f"{os.path.basename(jar)} has no readable Maven descriptor for {group}:{artifact}: {error}") from error
    pairs = {}
    for line in properties.splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            pairs[key.strip()] = value.strip()
    return pairs, pom


class ContainedMavenBuilder:
    """``build`` -> (jar, pom) inside ``out_dir``; ``build_inputs`` then names what produced them (base, overlay, argv, toolchain, result)."""

    def __init__(self, validator_factory: Callable[[str], Any], *, timeout: int = DEFAULT_PHASE_TIMEOUT_SECONDS) -> None:
        self.validator_factory = validator_factory
        self.timeout = timeout
        self.build_inputs: Optional[Dict[str, Any]] = None

    def build(self, *, root: str, base_commit: str, overlay: Mapping[str, str], publication: Coordinates, out_dir: str) -> Tuple[str, str]:
        from kriya.core.state_paths import ambient_state_directory
        from kriya.repository.git import GIT_READ_FAILURES, RepositoryContentFilterRefused
        from kriya.tools.containment import declare_execution_copy
        from kriya.tools.validate import execution_evidence
        from kriya.workflow.named_test_oracle import BaseTree, export_base
        from kriya.workflow.worktree import git_read_lines

        self.build_inputs = None
        _check_overlay(overlay)
        try:
            head = git_read_lines(root, "rev-parse", "HEAD")
        except GIT_READ_FAILURES:
            head = []
        if head != [base_commit]:
            # the contained build sees the checkout's sanitized Git metadata (bound to its HEAD): it must describe the revision being exported
            raise _refuse(MR_PROMOTION_INPUT_INVALID, f"{root} is not checked out at the declared base commit {base_commit}")
        try:
            base = BaseTree(root, base_commit)
        except GIT_READ_FAILURES as error:
            raise _refuse(MR_PROMOTION_INPUT_INVALID, f"base commit {base_commit} is unreadable: {type(error).__name__}") from error
        stage = os.path.join(ambient_state_directory(), _STAGING_DIR, uuid.uuid4().hex)
        export = os.path.join(stage, "workspace")
        try:
            os.makedirs(export, mode=0o700)
            try:
                export_base(base, export)
            except RepositoryContentFilterRefused as error:
                raise _refuse(MR_PROMOTION_INPUT_INVALID, str(error)) from error
            except RuntimeError as error:
                raise _refuse(MR_PROMOTION_INPUT_INVALID, str(error)) from error
            exported = _exported_files(export)
            if exported != base.paths:
                raise _refuse(MR_PROMOTION_INPUT_INVALID, "the export is not exactly the base tree: "
                              f"missing {sorted(base.paths - exported)[:5]}, extra {sorted(exported - base.paths)[:5]}")
            _write_overlay(export, overlay)
            validator = self.validator_factory(export)
            # SO-1R: the build's private Maven head starts from a byte-verified copy of the upstream repository's sealed base seed (durable across
            # processes, so the prepare runs have normally sealed it already; its goal sets include `package -DskipTests`). The export is git-less:
            # its creator declares the origin whose committed base the seed is derived from.
            validator.seed_origin_workspace = root
            declare_execution_copy(validator, export)   # D2 S3 (creator provenance): THIS function made the git-less copy, so it, not the factory, declares it
            pom = os.path.join(export, "pom.xml")
            if getattr(validator, "stack", None) != "java" or not os.path.isfile(pom) or os.path.islink(pom):
                raise _refuse(MR_PROMOTION_INPUT_INVALID, f"not a Maven project with a root pom.xml (stack: {getattr(validator, 'stack', None)})")
            try:
                group, artifact, version, packaging = declared_gav(pom)
            except (ET.ParseError, OSError) as error:
                raise _refuse(MR_PROMOTION_GAV_MISMATCH, f"pom.xml is unreadable: {error}") from error
            declared = (group, artifact, version)
            if (declared != (publication.group_id, publication.artifact_id, publication.version) or packaging != "jar"
                    or any("${" in value for value in declared)):
                raise _refuse(MR_PROMOTION_GAV_MISMATCH, f"pom.xml declares {':'.join(declared)} ({packaging}); the manifest publishes "
                              f"{publication.group_id}:{publication.artifact_id}:{publication.version} (jar)")
            inputs = {path: _sha256(os.path.join(export, path)) for path in sorted(set(overlay) | {"pom.xml"})}
            with validator.dependency_cache_scope():
                result = validator._run_maven_cmd(list(PACKAGE_GOALS), cwd=export, timeout=self.timeout, workspace_path=export)  # pylint: disable=protected-access
            if (not isinstance(result, dict) or result.get("target_started") is False or result.get("timeout") or result.get("timed_out")
                    or result.get("returncode") != 0):
                tail = f"{(result or {}).get('stdout', '')}\n{(result or {}).get('stderr', '')}"[-2000:] if isinstance(result, dict) else ""
                raise _refuse(MR_PROMOTION_BUILD_FAILED, f"contained `mvn {' '.join(PACKAGE_GOALS)}` did not succeed "
                              f"(returncode {(result or {}).get('returncode') if isinstance(result, dict) else None}): {tail}")
            changed = [path for path, digest in inputs.items() if not os.path.isfile(os.path.join(export, path)) or _sha256(os.path.join(export, path)) != digest]
            if changed:
                raise _refuse(MR_PROMOTION_INPUT_INVALID, f"build inputs changed during the build: {changed}")
            jar = os.path.join(export, "target", f"{artifact}-{version}.jar")
            if os.path.islink(jar) or not os.path.isfile(jar):
                raise _refuse(MR_PROMOTION_OUTPUT_INVALID, f"the build produced no regular target/{artifact}-{version}.jar")
            properties, embedded = _descriptor(jar, group, artifact)
            if (properties.get("groupId"), properties.get("artifactId"), properties.get("version")) != declared:
                raise _refuse(MR_PROMOTION_OUTPUT_INVALID, f"the jar's descriptor names {properties}, not {':'.join(declared)}")
            with open(pom, "rb") as handle:
                if handle.read() != embedded:
                    raise _refuse(MR_PROMOTION_OUTPUT_INVALID, "the jar embeds a different pom.xml than the project's")
            jar_out, pom_out = os.path.join(out_dir, os.path.basename(jar)), os.path.join(out_dir, f"{artifact}-{version}.pom")
            shutil.copyfile(jar, jar_out)
            shutil.copyfile(pom, pom_out)
            identity = getattr(validator, "toolchain_identity", None)
            self.build_inputs = {
                "purpose": "artifact production only (package -DskipTests); never verification evidence",
                "base_commit": base_commit, "base_tree_paths": len(base.paths),
                "overlay_digest": hashlib.sha256(json.dumps(dict(overlay), sort_keys=True).encode("utf-8")).hexdigest(),
                "input_digests": inputs, "argv": ["mvn", *PACKAGE_GOALS],
                # what the contained run itself attested (image digest, egress, resources) and its acquisition phase's record - never the
                # validator's declaration standing in for them; the declaration is kept beside them
                "execution_evidence": execution_evidence(result), "acquisition_evidence": result.get("acquisition_evidence"),
                "toolchain_declared": dataclasses.asdict(identity) if dataclasses.is_dataclass(identity) else None,
                "returncode": result.get("returncode"),
            }
            return jar_out, pom_out
        finally:
            shutil.rmtree(stage, ignore_errors=True)   # cleanup never changes the outcome decided above

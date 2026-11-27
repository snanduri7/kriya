"""MR-2 (owner rulings 2026-11-25, decision 4): a promoted upstream candidate artifact consumed by a downstream contained build.

What it is. In a coordinated multi-repository change, repository B is verified against repository A's CANDIDATE: the exact JAR/POM built from A's
verified candidate tree. That artifact is not external dependency material and never enters R3's ephemeral, writable dependency layer as ordinary
cache content (kriya/tools/dependency_cache.py). Each of its files is bound into B's contained Maven execution as a READ-ONLY bind mount at its
exact name in the GAV directory inside the per-scope local repository, for the acquisition and the offline run alike
(MAVEN-PACKAGE-PROTECTED-GAV-001; until 2026-11-27 the whole directory was one read-only mount, which made Maven's resolver bookkeeping write fail
and cyclonedx abort `package`):

* B's build resolves the GAV from that directory (Maven's local-repository layout), so B consumes exactly the promoted bytes;
* the bytes at that PATH stay the bound bytes for the whole command (MR-PROTECTED-GAV-IN-COMMAND-RENAME-001): a read-only file mount protects
  its inode, not its path, so every ancestor of the GAV directory inside the writable scope repository is a structural anchor (a read-write
  self-bind: EBUSY on rename or removal), the GAV directory itself is a read-only self-bind (nothing created, removed or renamed in it), and only
  the resolver's tracking file is writable in place (``protected_mounts``). MEASURED before the fix: a candidate test moved the GAV directory
  away, a fresh Surefire JVM loaded a forged JAR at the GAV path and the layout was restored before exit, so the post-command audit passed;
  after it, no ancestor up to ``/`` moves and nothing can be planted (tests/test_so_real_maven_proofs.py). The directory is still reset before
  and audited after every command (``verify_gav_directories``, defense in depth);
* what a mount cannot decide: the candidate's own build definition. B's sources may define classes of A's packages (its output directory
  precedes dependency JARs) and its POM may load in-JVM build extensions; the binding guarantees the bytes at the GAV path, not which class
  definition B's build ends up using;
* a GAV that is not bound resolves nowhere: a ``-SNAPSHOT`` of an upstream candidate is in no registry Kriya's acquisition may reach, so a missing
  binding fails the build (MEASURED, probes p5/p8), never falls back to a public copy.

The binding. One control document, ``<origin>/.kriya/control/protected_artifacts.json``, under the downstream workspace's trusted control path (a
candidate cannot write it: PLAT-039). Absent = no protected artifact (every single-repository run, unchanged). Each entry names the GAV, the
Kriya-owned store directory that holds the artifact's files, and each file's SHA-256. The store is checked BEFORE every contained command (it must
hold exactly the listed regular files with exactly those digests) and AFTER it (nothing changed while the command ran). Any malformed binding,
unsafe coordinate, missing or extra file, digest mismatch, unsupported tool, or a backend that does not isolate is a typed refusal
(``ProtectedArtifactError``, a ``ContainmentSetupError``): the command is not run, never run without the artifact or with other bytes.

This module never writes the binding and never builds the artifact; the MR coordinator's promotion does (it is the binding's only writer). It imports
only the containment primitives (a leaf), so the validator can use it without an import cycle.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from kriya.config.environment import KRIYA_DIRECTORY_NAME
from kriya.tools.containment import ContainmentSetupError, MountSpec

PROTECTED_ARTIFACTS_SCHEMA = "kriya.mr.protected_artifacts/1"
PROTECTED_ARTIFACTS_RELPATH = os.path.join(KRIYA_DIRECTORY_NAME, "control", "protected_artifacts.json")

PROTECTED_ARTIFACT_BINDING_INVALID = "PROTECTED_ARTIFACT_BINDING_INVALID"
PROTECTED_ARTIFACT_STORE_INVALID = "PROTECTED_ARTIFACT_STORE_INVALID"
PROTECTED_ARTIFACT_DIGEST_MISMATCH = "PROTECTED_ARTIFACT_DIGEST_MISMATCH"
PROTECTED_ARTIFACT_TOOL_UNSUPPORTED = "PROTECTED_ARTIFACT_TOOL_UNSUPPORTED"
PROTECTED_ARTIFACT_REQUIRES_ISOLATION = "PROTECTED_ARTIFACT_REQUIRES_ISOLATION"
PROTECTED_ARTIFACT_DIRECTORY_TAMPERED = "PROTECTED_ARTIFACT_DIRECTORY_TAMPERED"
PROTECTED_ARTIFACT_REASON_CODES = frozenset({
    PROTECTED_ARTIFACT_BINDING_INVALID, PROTECTED_ARTIFACT_STORE_INVALID, PROTECTED_ARTIFACT_DIGEST_MISMATCH,
    PROTECTED_ARTIFACT_TOOL_UNSUPPORTED, PROTECTED_ARTIFACT_REQUIRES_ISOLATION, PROTECTED_ARTIFACT_DIRECTORY_TAMPERED,
})

_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class ProtectedArtifactError(ContainmentSetupError):
    """A protected upstream artifact could not be given to contained execution on MR-2's terms. ``reason_code`` is one of
    PROTECTED_ARTIFACT_REASON_CODES. The command is not run."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code


def _safe_segment(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SEGMENT.fullmatch(value):
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"{label} {value!r} is not a safe Maven coordinate segment")
    return value


@dataclass(frozen=True)
class ProtectedArtifact:
    group_id: str
    artifact_id: str
    version: str
    store: str
    files: Tuple[Tuple[str, str], ...]   # (file name, sha256), sorted by name

    @property
    def gav(self) -> str:
        return f"{self.group_id}:{self.artifact_id}:{self.version}"

    @property
    def repository_relpath(self) -> str:
        """The GAV directory in Maven's local-repository layout (``group/as/path/artifact/version``)."""
        return "/".join([*self.group_id.split("."), self.artifact_id, self.version])


def _parse_entry(entry: Any) -> ProtectedArtifact:
    if not isinstance(entry, Mapping):
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, "an artifact entry is not an object")
    group_id = entry.get("group_id")
    if not isinstance(group_id, str) or not group_id:
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"group_id {group_id!r} is not a string")
    for part in group_id.split("."):
        _safe_segment(part, "group_id segment")
    artifact_id = _safe_segment(entry.get("artifact_id"), "artifact_id")
    version = _safe_segment(entry.get("version"), "version")
    store = entry.get("store")
    if not isinstance(store, str) or not os.path.isabs(store):
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"store {store!r} is not an absolute path")
    files = entry.get("files")
    if not isinstance(files, Mapping) or not files:
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"{group_id}:{artifact_id}:{version} names no files")
    pairs: List[Tuple[str, str]] = []
    for name, digest in files.items():
        if not isinstance(name, str) or not _FILE_NAME.fullmatch(name) or not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"file entry {name!r}: {digest!r} is not a safe name with a sha256")
        pairs.append((name, digest))
    names = {name for name, _ in pairs}
    for required in (f"{artifact_id}-{version}.jar", f"{artifact_id}-{version}.pom"):
        if required not in names:
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"{group_id}:{artifact_id}:{version} does not bind {required}")
    return ProtectedArtifact(group_id, artifact_id, version, os.path.normpath(store), tuple(sorted(pairs)))


def parse_binding(document: Any) -> Tuple[ProtectedArtifact, ...]:
    if not isinstance(document, Mapping) or document.get("schema") != PROTECTED_ARTIFACTS_SCHEMA:
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"the binding is not a {PROTECTED_ARTIFACTS_SCHEMA} document")
    entries = document.get("artifacts")
    if not isinstance(entries, list) or not entries:
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, "the binding names no artifacts")
    artifacts = tuple(_parse_entry(entry) for entry in entries)
    if len({artifact.gav for artifact in artifacts}) != len(artifacts):
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, "the binding names one GAV twice")
    return artifacts


def binding_path(origin_root: str) -> str:
    return os.path.join(origin_root, PROTECTED_ARTIFACTS_RELPATH)


def load_protected_artifacts(origin_root: str) -> Tuple[ProtectedArtifact, ...]:
    """The protected artifacts bound to the workspace ``origin_root``; () when it has no binding document."""
    path = binding_path(origin_root)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ()
    except OSError as error:
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"{path}: {error}") from error
    if not stat.S_ISREG(info.st_mode):
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"{path} is not a regular file")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as error:
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"{path}: {error}") from error
    return parse_binding(document)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_store(artifact: ProtectedArtifact) -> None:
    """The store holds exactly the bound regular files, each with its bound digest; else a typed refusal."""
    try:
        info = os.lstat(artifact.store)
    except OSError as error:
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_STORE_INVALID, f"{artifact.gav}: store {artifact.store}: {error}") from error
    if not stat.S_ISDIR(info.st_mode):
        raise ProtectedArtifactError(PROTECTED_ARTIFACT_STORE_INVALID, f"{artifact.gav}: store {artifact.store} is not a directory")
    bound = dict(artifact.files)
    present = set(os.listdir(artifact.store))
    if present != set(bound):
        raise ProtectedArtifactError(
            PROTECTED_ARTIFACT_STORE_INVALID,
            f"{artifact.gav}: store holds {sorted(present)} but the binding names {sorted(bound)}")
    for name, expected in sorted(bound.items()):
        path = os.path.join(artifact.store, name)
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_STORE_INVALID, f"{artifact.gav}: {name} is not a regular file")
        actual = _sha256(path)
        if actual != expected:
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_DIGEST_MISMATCH, f"{artifact.gav}: {name} is {actual}, the binding names {expected}")


#: MAVEN-PACKAGE-PROTECTED-GAV-001: the ONLY names Maven's resolver may leave beside the bound files in a protected GAV directory. MEASURED
#: (2026-11-27, Maven 3.9.16 in the pinned acquisition image, commons-text 5076f720 `clean package` consuming the run-9 commons-lang3 candidate
#: under DEPENDENCY_REGISTRY_ONLY): the update check of the -SNAPSHOT GAV records its outcome in ``resolver-status.properties`` (the resolver's
#: tracking file); cyclonedx makeAggregateBom fails the build when that write is refused. A tracking file carries no artifact bytes and
#: selects no file: resolution of this GAV still finds only the bound names, which are read-only file mounts. Anything else found there after
#: a command (another JAR/POM, a timestamped snapshot, a metadata file, a directory or a link) could change what resolves: a typed stop.
RESOLVER_BOOKKEEPING_NAMES = frozenset({"resolver-status.properties"})


def _remove_entry(path: str) -> None:
    """Remove one directory entry WITHOUT following it (a link is unlinked, never its target)."""
    info = os.lstat(path)
    if stat.S_ISDIR(info.st_mode):
        for name in os.listdir(path):
            _remove_entry(os.path.join(path, name))
        os.rmdir(path)
    else:
        os.unlink(path)


def _gav_directory(cache_host: str, relpath: str) -> str:
    """The GAV directory inside the Kriya-owned scope repository, made a real directory component by component. The repository is writable
    by contained commands, so any component a command replaced with a link or a file is removed (never followed) and recreated: nothing Kriya
    does here ever reaches outside ``cache_host``. Runs only between commands (no container shares the scope repository meanwhile)."""
    path = cache_host
    for part in relpath.split("/"):
        path = os.path.join(path, part)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            os.mkdir(path, 0o700)
            continue
        if not stat.S_ISDIR(info.st_mode):
            _remove_entry(path)
            os.mkdir(path, 0o700)
    return path


def _placeholder(path: str, mode: int) -> None:
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode))


def protected_mounts(
    artifacts: Sequence[ProtectedArtifact], *, cache_host: str, cache_mount: str,
) -> Tuple[MountSpec, ...]:
    """The mounts that bind each verified store FILE at its exact name in its GAV directory inside the per-scope local repository ``cache_host``
    (mounted at ``cache_mount``), such that the bytes at that PATH are the bound bytes for the whole command, not only at its end
    (MR-PROTECTED-GAV-IN-COMMAND-RENAME-001). A read-only file mount protects its inode, never its path: a writable ancestor can be renamed away
    (the mount moves with it) and the path re-created over other bytes (MEASURED: a fresh Surefire JVM loaded a forged JAR that way and the
    command restored the layout before exit). So, from the outside in:

    * every ancestor between the repository root and the GAV directory is a STRUCTURAL ANCHOR - bound read-write onto itself, the pattern of the
      workspace's ``.kriya`` anchor (kriya/tools/containment_oci.py): a mount point cannot be renamed, removed or replaced (EBUSY), while Maven
      still writes the rest of the repository beneath it;
    * the GAV directory is bound READ-ONLY onto itself: nothing can be created, removed or renamed in it (no planted snapshot, metadata or link);
    * each bound file is a READ-ONLY file mount of the store file over its placeholder;
    * ``resolver-status.properties`` (MAVEN-PACKAGE-PROTECTED-GAV-001: Maven 3.9's resolver records its snapshot update check there and cyclonedx
      aborts ``package`` when it cannot) is a Kriya-created empty file bound READ-WRITE over itself; the resolver updates it in place (TRACED,
      resolver 1.9.27 DefaultTrackingFileManager.update: FileChannel.open(CREATE, WRITE), lock, truncate, write).

    The GAV directory is reset by Kriya before every command (any entry removed without following it) and audited after it
    (``verify_gav_directories``, defense in depth). Every directory this binds exists on the host as a real directory (``_gav_directory``)."""
    relpaths = [artifact.repository_relpath for artifact in artifacts]
    for relpath in relpaths:
        if any(other != relpath and other.startswith(relpath + "/") for other in relpaths):
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_BINDING_INVALID, f"the GAV directory {relpath!r} contains another protected GAV")
    anchors: List[str] = []
    gav_mounts: List[MountSpec] = []
    file_mounts: List[MountSpec] = []

    def bind(relpath: str, writable: bool) -> MountSpec:
        return MountSpec(host_path=os.path.join(cache_host, *relpath.split("/")), container_path=f"{cache_mount}/{relpath}", writable=writable)

    for artifact in artifacts:
        verify_store(artifact)
        target = _gav_directory(cache_host, artifact.repository_relpath)
        for name in os.listdir(target):
            _remove_entry(os.path.join(target, name))
        parts = artifact.repository_relpath.split("/")
        anchors.extend("/".join(parts[:depth]) for depth in range(1, len(parts)))
        gav_mounts.append(bind(artifact.repository_relpath, writable=False))
        for name, _digest in artifact.files:
            _placeholder(os.path.join(target, name), 0o400)
            file_mounts.append(MountSpec(host_path=os.path.join(artifact.store, name),
                                         container_path=f"{cache_mount}/{artifact.repository_relpath}/{name}", writable=False))
        for name in sorted(RESOLVER_BOOKKEEPING_NAMES):
            _placeholder(os.path.join(target, name), 0o600)
            file_mounts.append(bind(f"{artifact.repository_relpath}/{name}", writable=True))
    anchor_mounts = [bind(relpath, writable=True) for relpath in sorted(set(anchors), key=lambda r: (r.count("/"), r))]
    return tuple(anchor_mounts + gav_mounts + file_mounts)


def verify_gav_directories(artifacts: Iterable[ProtectedArtifact], *, cache_host: str) -> None:
    """After a command: each protected GAV directory holds the bound names (still the empty regular-file mount points) plus, at most, the
    resolver's bookkeeping files (regular files). Anything else is PROTECTED_ARTIFACT_DIRECTORY_TAMPERED: the command's result is never used."""
    for artifact in artifacts:
        target = os.path.join(cache_host, *artifact.repository_relpath.split("/"))
        bound = {name for name, _digest in artifact.files}
        try:
            info = os.lstat(target)
            if not stat.S_ISDIR(info.st_mode):
                raise ProtectedArtifactError(PROTECTED_ARTIFACT_DIRECTORY_TAMPERED, f"{artifact.gav}: its GAV directory was replaced")
            entries = os.listdir(target)
        except OSError as error:
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_DIRECTORY_TAMPERED, f"{artifact.gav}: its GAV directory: {error}") from error
        problems = []
        if not bound <= set(entries):
            problems.append(f"mount point(s) removed: {sorted(bound - set(entries))}")
        for name in sorted(entries):
            entry = os.lstat(os.path.join(target, name))
            if name in bound:
                if not stat.S_ISREG(entry.st_mode) or entry.st_size != 0:
                    problems.append(f"mount point {name} was replaced")
            elif name not in RESOLVER_BOOKKEEPING_NAMES or not stat.S_ISREG(entry.st_mode):
                problems.append(f"unexpected entry {name}")
        if problems:
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_DIRECTORY_TAMPERED, f"{artifact.gav}: " + "; ".join(problems))


def verify_unchanged(artifacts: Iterable[ProtectedArtifact]) -> None:
    for artifact in artifacts:
        verify_store(artifact)


def binding_identity(artifacts: Sequence[ProtectedArtifact]) -> Optional[str]:
    """A digest over every bound GAV and file digest (evidence identity); None when nothing is bound."""
    if not artifacts:
        return None
    canonical = json.dumps(
        [{"gav": artifact.gav, "files": dict(artifact.files)} for artifact in sorted(artifacts, key=lambda a: a.gav)],
        sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def binding_document(entries: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """The binding document for ``entries`` (validated by parsing it back); used by the coordinator, the binding's only writer."""
    document = {"schema": PROTECTED_ARTIFACTS_SCHEMA, "artifacts": list(entries)}
    parse_binding(document)
    return document

"""R3 (Wave-2 final closure, owner decision 2026-10-28): the dependency cache a gate mounts is EPHEMERAL, never a persistent writable directory.

Why. A verification gate runs candidate-controlled code (a test, a build, the plugins and extensions its POM names). The Maven local repository and the Gradle
user home it was given used to be ONE persistent per-workspace directory mounted read-write into every gate (and into the registry-scoped acquisition phase,
which runs the same goals). MEASURED at f3b7d39: a candidate test rewrote the cached ``junit-4.13.2.jar`` and a LATER gate, with an honest failing candidate,
reported BUILD SUCCESS; the sidecar checksum no longer matched and nothing looked. The writer and every consumer were in one trust class, so the cache was an
unbounded channel from any earlier candidate (also a rejected one) to the verdict of the next gate, the baseline and the authority oracle.

What a gate gets instead. Each outermost verification scope (a gate, a ``verification_session``, an authority-bundle run) is given a FRESH, empty,
run-local dependency directory under ``<state>/gate-caches/``, writable by that scope's containers only (offline execution and the registry-scoped acquisition
that precedes it share it, so the offline retry finds what the acquisition fetched), and removed when the scope ends. Nothing a candidate writes there flows
back into any other scope. No persistent dependency material is mounted into candidate-controlled execution at all: Kriya has no acquisition that runs no
candidate code (a POM names build extensions and plugin coordinates; even ``dependency:go-offline`` loads them), so there is no safe promotion seam, and
whatever the pre-R3 persistent directories hold was written by candidate code and is unprovenanced. The accepted cost is reduced cache reuse.

The Python project venv is the same surface (``<worktree>/.kriya/venv``): the pip-install step runs candidate-declared install and build hooks with the
venv WRITABLE, and the venv used to be reused across attempts. MEASURED at ebd022a: a hook in attempt 1 planted a pytest plugin that made attempt 2's
honest failing test pass. The venv now has the lifetime of the verification scope that builds it: ``discard_project_venv`` removes it when the
outermost scope opens (anything an earlier run or scope left is unprovenanced) and when it closes.

Where a gate executes in a view (the Git-work-tree case), the venv is bind-mounted into the view from a HOST source, and that source is an ephemeral unit of this module too
(``create_ephemeral_cache(state, "venv")``; PYTHON-VENV-SOURCE-REUSE-001). MEASURED (v2 A/B, SPRINT_LOG 12h): removing and recreating one host pathname that is bound into containers
moments later fails transiently under load (13/60 creations, ENOENT on the first write), a never-used pathname 0/60. So every creation attempt - the first, the bounded retry, a rebuild after
a dropped dependency - gets its own unit, units are kept until the outermost scope ends (so no allocated pathname can be handed out again inside it) and are then removed. The scope's
stored source is the only authority for what is mounted: ``<origin>/.kriya/venv`` is discarded at entry like before but is never consulted afterwards, so whatever a candidate plants
there cannot reach a mount. A gate that executes in place has no view and no bind source; its venv stays inside the workspace mount.

The empty working directory of the Maven tooling acquisition (``_acquire_maven_tooling``) is a unit of this module too (``create_ephemeral_cache(state, "tooling")``;
MAVEN-TOOLING-SCRATCH-CLEANUP-001), not a ``TemporaryDirectory``: MEASURED on Docker Desktop (macOS), the host cannot delete a directory for 0.5-2.3 s after a container with
read-only mask mounts under it exits, and a ``TemporaryDirectory`` exit raised that out of an acquisition that had succeeded. Removal after the last use is attempted and
never changes the outcome; a failure is logged with the exact path (``remove_ephemeral_cache``) and the dead-owner sweep removes the residue later.

The structural guard. ``is_ephemeral_cache`` is what the OCI backend consults (``containment_oci._require_ephemeral_writable_caches``) before any docker
resource exists: a profile that mounts a dependency cache WRITABLE must name a directory this module created (a Kriya-owned marker in the unit directory
above it, which is never mounted). Anything else is the typed refusal ``PERSISTENT_DEPENDENCY_CACHE_WRITABLE``; a gate that asks for a cache outside a
scope gets ``DEPENDENCY_CACHE_SCOPE_REQUIRED`` (both ``kriya.tools.containment.DependencyCacheError``). Never a fallback. This module imports nothing of
Kriya's but the ``.kriya`` directory-name constant (a leaf), so the OCI backend and the validator can both use it without an import cycle.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional

from kriya.config.environment import KRIYA_DIRECTORY_NAME

logger = logging.getLogger(__name__)

CACHES_DIRECTORY = "gate-caches"
PROJECT_VENV = (KRIYA_DIRECTORY_NAME, "venv")
EPHEMERAL_MARKER = ".kriya-ephemeral-dependency-cache"
_UNIT_PREFIX = "cache-"


def caches_directory(state_root: str) -> str:
    """Where ephemeral dependency layers live: under the Kriya state root, never inside a worktree or an owner workspace."""
    return os.path.join(os.path.realpath(state_root), CACHES_DIRECTORY)


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _remove_tree(path: str) -> None:
    for directory, _dirnames, _filenames in os.walk(path):
        os.chmod(directory, 0o700)  # a build may have made its own directories read-only; they are still Kriya's to remove
    shutil.rmtree(path, ignore_errors=True)


def _sweep_dead_units(base: str) -> None:
    """Units a crashed process left behind (its pid is in the unit name and the marker). A live process's unit is never touched."""
    try:
        names = os.listdir(base)
    except OSError:
        return
    for name in names:
        if not name.startswith(_UNIT_PREFIX):
            continue
        try:
            pid = int(name[len(_UNIT_PREFIX):].split("-", 1)[0])
        except ValueError:
            continue
        if not _process_alive(pid):
            _remove_tree(os.path.join(base, name))


def discard_project_venv(workspace_path: str) -> bool:
    """Remove the project venv entry of ``workspace_path`` (never its target when it is a link: the link itself goes; a plain file is unlinked too). True when nothing is left there."""
    venv = os.path.join(workspace_path, *PROJECT_VENV)
    if os.path.islink(venv) or (os.path.lexists(venv) and not os.path.isdir(venv)):
        os.unlink(venv)  # a link or a plain file is unlinked as itself: never followed, and ``shutil.rmtree`` would leave a file in place
    elif os.path.lexists(venv):
        _remove_tree(venv)
    return not os.path.lexists(venv)


def create_ephemeral_cache(state_root: str, tool: str) -> str:
    """A fresh, empty dependency directory for ``tool`` (``maven``, ``gradle``), owned by one scope. Returns the directory to mount. An ``OSError`` is the caller's
    (the validator turns it into the typed refusal)."""
    base = caches_directory(state_root)
    os.makedirs(base, mode=0o700, exist_ok=True)
    _sweep_dead_units(base)
    unit = tempfile.mkdtemp(prefix=f"{_UNIT_PREFIX}{os.getpid()}-", dir=base)
    with open(os.path.join(unit, EPHEMERAL_MARKER), "w", encoding="utf-8") as marker:
        json.dump({"pid": os.getpid(), "tool": tool}, marker)
    cache = os.path.join(unit, tool)
    os.mkdir(cache, 0o700)
    return os.path.realpath(cache)


def remove_ephemeral_cache(path: str) -> None:
    """Remove the unit holding ``path``. Cleanup is never part of a gate's truth: a failure is logged and the directory is left for the next sweep."""
    unit = os.path.dirname(os.path.realpath(path))
    if not os.path.isfile(os.path.join(unit, EPHEMERAL_MARKER)):
        logger.warning("Refusing to remove %s: it is not an ephemeral dependency cache unit", unit)
        return
    try:
        _remove_tree(unit)
    except Exception as error:  # noqa: BLE001 - cleanup must not turn a verdict into an error; reported, not hidden
        logger.warning("Ephemeral dependency cache %s could not be removed (%s); it is left for the next sweep", unit, error)
        return
    if os.path.lexists(unit):  # ``_remove_tree`` ignores per-entry errors (Docker Desktop may hold a just-unmounted directory): the residue is reported with its exact path
        logger.warning("Ephemeral dependency cache %s could not be fully removed; it is left for the next sweep (its owner process: %s)", unit, os.getpid())


# MAVEN-DEPENDENCY-SEED-002 (SO-1R; owner ruling A, 2026-11-26). R3 stays exactly as above for every PRIVATE head: a fresh directory per
# outermost verification scope, writable by that scope only, removed with it. What changes is what a Maven head STARTS WITH: a byte-verified COPY
# of the one SEALED base seed of the repository's committed base (``populate_from_seed``) instead of nothing. The seed itself is never mounted: no
# container, candidate or gate ever sees its directory; a candidate write lands in its own copy and dies with its scope. MEASURED on the MR-2
# commons-text seed (2266 files, 143 MB): a copy 0.62 s, hashing every file 0.18 s.
#
# What a seed may hold. It is acquired by ONE contained registry-scoped acquisition over an export of the operator's COMMITTED tree (never a work
# tree, never candidate content) and proven complete offline by its builder (kriya/tools/validate.py), then SEALED here: SNAPSHOT versions (mutable
# bytes), failed-lookup markers and resolver status files are stripped; the protected upstream GAVs are stripped (their only source is the bound
# read-only mount); a link or a special file refuses the seal; every file is bound by size and SHA-256 in a manifest that also carries the
# acquisition provenance, and the manifest's own digest is the ``SEALED`` marker. A seed is published by an atomic rename (a concurrent builder of
# the same key loses the race and discards its copy) and reused by every later scope and process with the same key; ``populate_from_seed``
# re-verifies every byte it copies and refuses (``SeedIntegrityError``) on any difference - a tampered or incomplete seed is never consumed. Seeds
# idle for a day beyond the newest ``_MAX_SEEDS`` are removed. Every attempt leaves a durable record under ``attempts/`` (never swept).
SEEDS_DIRECTORY = "dependency-seeds"
SEED_SEALED = "SEALED"
SEED_MANIFEST = "manifest.json"
SEED_REPOSITORY = "m2"
SEED_ATTEMPTS = "attempts"
SEED_SCHEMA = "kriya.dependency_seed/2"
_SEED_LAST_USED = "last_used"
_MAX_SEEDS = 6
_SEED_EVICTION_IDLE_SECONDS = 86400
_STRIPPED_FILES = frozenset({"resolver-status.properties"})


class SeedIntegrityError(RuntimeError):
    """A seed whose bytes, file set or manifest differ from what was sealed, or an acquired repository that cannot be sealed: never consumed."""


# SO-1R GREENFIELD (owner ruling 4, 2026-12-04: "an empty bootstrap must not permanently disable caching once a valid POM exists"). MEASURED (Scenario D
# live-1, run 20261204T101049-a8844365): the committed base of a greenfield run is Kriya's empty bootstrap tree for the WHOLE run (Kriya never commits to it),
# so the one seed attempt acquired nothing (SeedIntegrityError "empty after stripping"), the key stayed failed, and every compile and test gate re-acquired
# its dependencies (~25 s + ~27 s per unit, ~544 s of the run) although s2..s11 never changed the POM. When - and only when - the committed base has no root
# pom.xml, the seed is derived from the BUILD DEFINITION of the tree the gate verifies: every ``pom.xml`` and every file under the root ``.mvn/``, keyed by
# their exact content identities (a changed POM is a new key: a seed never crosses a build-definition change) and acquired over an export holding ONLY those
# files plus a Kriya-authored placeholder test class per POM directory - no candidate source is ever compiled or executed by the seed acquisition, so its
# bytes are a function of its key (the build definition, the registry authority and the toolchain), exactly what a gate with that build definition acquires
# for itself. MEASURED (D reference POM, host, Maven 3.9.16): a POM-only export left the Surefire provider unresolved (an offline test run then failed on
# surefire-junit-platform); with the placeholder the offline compile and a real offline test run both succeed.
GREENFIELD_BUILD_DEFINITION_RECIPE = "kriya.greenfield_build_definition/1"
SEED_PROBE_RELPATH = os.path.join("src", "test", "java", "KriyaSeedProbe.java")
_SEED_PROBE_SOURCE = b"final class KriyaSeedProbe {\n}\n"
_BUILD_DEFINITION_SKIP_DIRS = frozenset({".git", KRIYA_DIRECTORY_NAME, "target", "node_modules"})


def maven_build_definition(root: str) -> Optional[Dict[str, Optional[str]]]:
    """``relpath -> content identity`` of the Maven build definition of the tree ``root``: every ``pom.xml`` (outside ``.git``, ``.kriya``, ``target``,
    ``node_modules``) and every file under the root ``.mvn/``. None - nothing to derive a seed from - when ``root`` has no root ``pom.xml`` regular file, or
    any build-definition entry is a link or not a regular file (refused, never followed)."""
    from kriya.repository.snapshot import _content_identity

    root_pom = os.path.join(root, "pom.xml")
    if os.path.islink(root_pom) or not os.path.isfile(root_pom):
        return None
    files: Dict[str, Optional[str]] = {}
    for directory, dirnames, filenames in os.walk(root):
        relative_dir = os.path.relpath(directory, root)
        dirnames[:] = sorted(name for name in dirnames if name not in _BUILD_DEFINITION_SKIP_DIRS)
        under_mvn = relative_dir.split(os.sep, 1)[0] == ".mvn"   # a relative walk path: its first component (no containment question)
        if under_mvn and any(os.path.islink(os.path.join(directory, name)) for name in dirnames):
            return None
        for name in sorted(filenames):
            relpath = os.path.normpath(os.path.join(relative_dir, name)).replace(os.sep, "/")
            if name != "pom.xml" and not under_mvn:
                continue
            path = os.path.join(directory, name)
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return None
            files[relpath] = _content_identity(path)
    if os.path.islink(os.path.join(root, ".mvn")):
        return None
    return files


def export_build_definition(root: str, build_definition: Dict[str, Optional[str]], export: str) -> None:
    """Copy exactly ``build_definition`` from ``root`` into ``export`` and prove every copy against the identity it was keyed by (a file changed since the
    key was computed is ``BoundTreeError``: the seed is never built from bytes other than its key's), then add the placeholder test class to every POM
    directory that has none at that path."""
    from kriya.repository.bound_tree import copy_and_prove

    copy_and_prove(root, export, set(build_definition), dict(build_definition), manifest_given=True)
    for relpath in sorted(build_definition):
        if os.path.basename(relpath) == "pom.xml":
            probe = os.path.join(export, os.path.dirname(relpath), SEED_PROBE_RELPATH)
            if not os.path.lexists(probe):
                os.makedirs(os.path.dirname(probe), exist_ok=True)
                with open(probe, "xb") as handle:
                    handle.write(_SEED_PROBE_SOURCE)


def seeds_directory(state_root: str) -> str:
    base = os.path.join(os.path.realpath(state_root), SEEDS_DIRECTORY)
    os.makedirs(base, mode=0o700, exist_ok=True)
    return base


def sealed_seed(state_root: str, key: str) -> Optional[str]:
    """The published seed directory of ``key``, or None. (Its bytes are verified by ``populate_from_seed`` at every use, never here.)"""
    path = os.path.join(seeds_directory(state_root), key)
    if os.path.islink(path) or not os.path.isfile(os.path.join(path, SEED_SEALED)):
        return None
    return path


def staging_directory(state_root: str) -> str:
    """A fresh private directory a seed is acquired into before sealing (``seal_seed`` publishes or removes it; ``discard_staging`` on failure)."""
    return tempfile.mkdtemp(prefix=f".staging-{os.getpid()}-", dir=seeds_directory(state_root))


def discard_staging(staging: str) -> None:
    _remove_sealed_tree(staging)


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _unlink_entry(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        _remove_tree(path)
    else:
        os.unlink(path)


def _strip(repository: str, protected_relpaths: Iterable[str]) -> List[str]:
    """Remove what a seed never carries; returns the removed repository-relative paths (sorted). A link or a special file anywhere refuses."""
    removed: List[str] = []
    for relpath in protected_relpaths:
        target = os.path.join(repository, *relpath.split("/"))
        if os.path.lexists(target):
            _unlink_entry(target)
            removed.append(relpath)
    for directory, dirnames, filenames in os.walk(repository):
        for name in list(dirnames):
            path = os.path.join(directory, name)
            if os.path.islink(path):
                raise SeedIntegrityError(f"the acquired repository holds a link: {os.path.relpath(path, repository)}")
            if name.endswith("-SNAPSHOT"):
                _remove_tree(path)
                dirnames.remove(name)
                removed.append(os.path.relpath(path, repository).replace(os.sep, "/"))
        for name in filenames:
            path = os.path.join(directory, name)
            if os.path.islink(path) or not stat.S_ISREG(os.lstat(path).st_mode):
                raise SeedIntegrityError(f"the acquired repository holds a non-regular file: {os.path.relpath(path, repository)}")
            if name.endswith(".lastUpdated") or name in _STRIPPED_FILES:
                os.unlink(path)
                removed.append(os.path.relpath(path, repository).replace(os.sep, "/"))
    return sorted(removed)


def _file_table(repository: str) -> Dict[str, List[Any]]:
    table: Dict[str, List[Any]] = {}
    for directory, dirnames, filenames in os.walk(repository):
        dirnames.sort()
        for name in sorted(filenames):
            path = os.path.join(directory, name)
            table[os.path.relpath(path, repository).replace(os.sep, "/")] = [os.lstat(path).st_size, _sha256_file(path)]
    return table


def seal_seed(staging: str, *, state_root: str, key: str, provenance: Dict[str, Any], protected_relpaths: Iterable[str] = ()) -> str:
    """Seal the repository acquired into ``<staging>/m2`` and publish it as the seed of ``key``; returns the published directory. A concurrent
    publisher of the same key wins: this copy is discarded and the published seed returned. Raises SeedIntegrityError (staging removed) when the
    repository holds a link or a special file, or is empty after stripping."""
    repository = os.path.join(staging, SEED_REPOSITORY)
    try:
        if not os.path.isdir(repository) or os.path.islink(repository):
            raise SeedIntegrityError("nothing was acquired")
        removed = _strip(repository, protected_relpaths)
        files = _file_table(repository)
        if not files:
            raise SeedIntegrityError("the acquired repository is empty after stripping")
        manifest = json.dumps({"schema": SEED_SCHEMA, "key": key, "files": files, "stripped": removed, "provenance": provenance},
                              sort_keys=True).encode("utf-8")
        with open(os.path.join(staging, SEED_MANIFEST), "wb") as handle:
            handle.write(manifest)
        for directory, _dirnames, filenames in os.walk(repository, topdown=False):
            for name in filenames:
                os.chmod(os.path.join(directory, name), 0o444)
            os.chmod(directory, 0o555)
        with open(os.path.join(staging, SEED_SEALED), "w", encoding="utf-8") as handle:
            handle.write(hashlib.sha256(manifest).hexdigest())
    except BaseException:
        _remove_sealed_tree(staging)
        raise
    target = os.path.join(seeds_directory(state_root), key)
    try:
        os.rename(staging, target)
    except OSError:
        _remove_sealed_tree(staging)          # another process published the same key first: its seed is the seed
        if sealed_seed(state_root, key) is None:
            raise
    _evict_idle_seeds(state_root, keep=key)
    return target


def _remove_sealed_tree(path: str) -> None:
    for directory, dirnames, _ in os.walk(path):
        for name in dirnames:
            try:
                os.chmod(os.path.join(directory, name), 0o700)
            except OSError:
                pass
    _remove_tree(path)


def _evict_idle_seeds(state_root: str, keep: str) -> None:
    base = seeds_directory(state_root)
    entries = []
    for name in os.listdir(base):
        path = os.path.join(base, name)
        if name == keep or not os.path.isfile(os.path.join(path, SEED_SEALED)):
            continue
        marker = os.path.join(path, _SEED_LAST_USED)
        entries.append((os.path.getmtime(marker) if os.path.exists(marker) else os.path.getmtime(path), path))
    entries.sort(reverse=True)
    for used, path in entries[max(0, _MAX_SEEDS - 1):]:
        if time.time() - used > _SEED_EVICTION_IDLE_SECONDS:
            _remove_sealed_tree(path)


def _read_manifest(seed: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(seed, SEED_MANIFEST), "rb") as handle:
            raw = handle.read()
        with open(os.path.join(seed, SEED_SEALED), "r", encoding="utf-8") as handle:
            sealed = handle.read().strip()
    except OSError as error:
        raise SeedIntegrityError(f"the seed's manifest is unreadable: {error}") from error
    if hashlib.sha256(raw).hexdigest() != sealed:
        raise SeedIntegrityError("the seed's manifest does not match its seal")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except ValueError as error:
        raise SeedIntegrityError("the seed's manifest is not JSON") from error
    if not isinstance(manifest, dict) or manifest.get("schema") != SEED_SCHEMA or not isinstance(manifest.get("files"), dict):
        raise SeedIntegrityError("the seed's manifest has an unknown schema")
    return manifest


def _touch_last_used(seed: str) -> None:
    marker = os.path.join(seed, _SEED_LAST_USED)
    try:
        with open(marker, "a", encoding="utf-8"):
            pass
        os.utime(marker)
    except OSError:
        pass  # only the eviction hint is lost


def populate_from_seed(seed: str, head: str) -> int:
    """Copy the sealed seed's repository into the private, empty ``head``, verifying every byte copied against the sealed manifest and the exact
    file set (nothing missing, nothing extra, no link). Returns the file count. On any difference the head is emptied again and SeedIntegrityError
    raised: a tampered or incomplete seed never reaches a gate."""
    manifest = _read_manifest(seed)
    expected: Dict[str, List[Any]] = manifest["files"]
    repository = os.path.join(seed, SEED_REPOSITORY)
    if os.path.islink(repository) or not os.path.isdir(repository):
        raise SeedIntegrityError("the seed has no repository directory")
    _touch_last_used(seed)
    copied = 0
    try:
        for directory, dirnames, filenames in os.walk(repository):
            relative_dir = os.path.relpath(directory, repository)
            target_dir = head if relative_dir == "." else os.path.join(head, relative_dir)
            os.makedirs(target_dir, mode=0o700, exist_ok=True)
            for name in dirnames:
                if os.path.islink(os.path.join(directory, name)):
                    raise SeedIntegrityError(f"the seed holds a link: {os.path.join(relative_dir, name)}")
            for name in filenames:
                source = os.path.join(directory, name)
                relpath = os.path.normpath(os.path.join(relative_dir, name)).replace(os.sep, "/")
                bound = expected.get(relpath)
                if bound is None or os.path.islink(source) or not stat.S_ISREG(os.lstat(source).st_mode):
                    raise SeedIntegrityError(f"the seed holds a file its manifest does not bind: {relpath}")
                with open(source, "rb") as handle:
                    data = handle.read()
                if len(data) != bound[0] or hashlib.sha256(data).hexdigest() != bound[1]:
                    raise SeedIntegrityError(f"the seed's {relpath} differs from its sealed digest")
                destination = os.path.join(target_dir, name)
                with open(destination, "xb") as out:
                    out.write(data)
                os.chmod(destination, 0o600)
                copied += 1
        if copied != len(expected):
            raise SeedIntegrityError(f"the seed lacks {len(expected) - copied} file(s) its manifest binds")
    except BaseException:
        for entry in os.listdir(head):
            _unlink_entry(os.path.join(head, entry))
        raise
    return copied


def record_seed_attempt(state_root: str, key: str, record: Dict[str, Any]) -> str:
    """Durable evidence of one seed attempt (sealed, incomplete or failed), never swept with its process (the MR-2 run 9 Lang-apply seed's record
    was lost to the dead-process sweep). Returns the record's path."""
    directory = os.path.join(os.path.realpath(state_root), SEEDS_DIRECTORY + "-" + SEED_ATTEMPTS)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    path = os.path.join(directory, f"{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{key[:16]}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({**record, "key": key}, handle, sort_keys=True)
    return path


def sweep_legacy_seeds(state_root: str) -> None:
    """Remove the per-process seeds of MAVEN-DEPENDENCY-SEED-001 (``seed-<pid>-...``) and the staging directories (``.staging-<pid>-...``) whose
    process is gone. A published seed (named by its key) is never touched here."""
    base = seeds_directory(state_root)
    for name in os.listdir(base):
        prefix = "seed-" if name.startswith("seed-") else ".staging-" if name.startswith(".staging-") else None
        if prefix is None:
            continue
        try:
            pid = int(name[len(prefix):].split("-", 1)[0])
        except ValueError:
            continue
        if pid != os.getpid() and not _process_alive(pid):
            _remove_sealed_tree(os.path.join(base, name))


def is_ephemeral_cache(path: str) -> bool:
    """Whether ``path`` is a dependency directory this module created: a real directory (never a link) directly inside a unit that carries the marker
    and sits in ``gate-caches``. The marker is in the unit, which no container mounts."""
    if os.path.islink(path) or not os.path.isdir(path):
        return False
    unit = os.path.dirname(os.path.realpath(path))
    return (os.path.basename(os.path.dirname(unit)) == CACHES_DIRECTORY
            and os.path.basename(unit).startswith(_UNIT_PREFIX)
            and os.path.isfile(os.path.join(unit, EPHEMERAL_MARKER)))

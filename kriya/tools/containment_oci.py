"""SEC-001-P6: the production OCI/container `ContainmentBackend`.

Translates a backend-independent `ContainmentProfile` (kriya/tools/
containment.py) into a real `docker run` invocation - this is the ONLY
module in Kriya that knows what "docker" or "container" means; every
other module (including `ContainmentProfile`/`ProcessController` itself)
stays mechanism-agnostic, per the design's own charter.

Composed into the common execution boundary via `PreparedContainment.
command_prefix` (a real `docker run [flags] image` argv prepended to the
caller's own command) and `PreparedContainment.cleanup` (an authoritative
`docker rm -f` teardown - see that field's own docstring for why
`ProcessController`'s host-side process-group kill alone is not enough
for a VM-mediated container runtime like Docker Desktop on macOS).

Current development platform is macOS/Apple Silicon, where Docker Desktop
runs containers inside a Linux VM (confirmed live, 2026-09-11: linuxkit
kernel, aarch64) - nothing in this module is macOS-specific, it only ever
calls the `docker` CLI, which is the same interface CI/Linux uses. No
macOS-specific behavior is hard-coded (Invariant: no unsupported macOS
mechanism may become the production security guarantee - this backend's
guarantee comes from the OCI runtime, not from any macOS primitive).

SEC-006 (2026-09-12): `NetworkAuthority.DEPENDENCY_REGISTRY_ONLY` is now a
real, enforced mechanism - see `_prepare_registry_scoped` and the module
docstring section below - rather than the honest-refusal stub this module
used to raise. See docs/architecture/SEC006_REGISTRY_SCOPED_EGRESS_DESIGN.md
(if present) / the risk register entry for the full design rationale;
summarized here because this is the one module that actually implements it:

    Kriya registry authority (AutonomyConfig.acquisition_registry_hosts)
        -> a per-RUN Squid forward proxy, hostname-ACL'd to exactly those
           hosts, on a fresh per-run Docker network (never shared across
           concurrent runs - no union ACL, no refcounting, so authority
           isolation between two concurrent runs is structural, not proven
           by a separate check)
        -> the acquisition container's OWN iptables (installed by a
           trusted Kriya-authored setup script running as root, BEFORE
           the untrusted command starts): default-deny, loopback + the
           proxy's fixed IP:port only, DNS ports dropped outright (the
           client never needs to resolve anything - the proxy resolves
           registry hostnames on its own), IPv6 closed via sysctl with an
           ip6tables fallback and a live self-test
        -> privilege drop (`setpriv`, not `su`/setuid - stays compatible
           with `--security-opt no-new-privileges`) to a fixed non-root,
           non-CAP_NET_ADMIN UID before the untrusted mvn/pip command ever
           runs - it structurally cannot alter the rules that constrain it
        -> the untrusted command itself, routed through the proxy (Maven
           needs `MAVEN_OPTS`-based proxy properties, NOT just
           `http_proxy`/`https_proxy` - the JVM does not honor those)

A setup failure inside that script (proxy unreachable, firewall/IPv6
verification failed, self-test detected a live bypass) prints a fixed
sentinel and exits a reserved code - `finalize_registry_acquisition_result`
(called by every acquisition call site right after `controller.run()`)
turns that into a `RegistryAcquisitionSetupError`, never an ordinary
"the build failed" result, so a containment failure can never be
misread as a code-level acquisition failure (or silently ignored).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

from kriya.config.environment import oci_image
from kriya.platform.filesystem_semantics import PathRelation, path_relation
from kriya.platform.services import platform_services
from kriya.policy.authority_namespace import AuthorityNamespaceUnsafeError, create_workspace_authority_namespace
from kriya.policy.protected_authority_paths import WORKSPACE_ANCHOR_RELPATH, WORKSPACE_AUTHORITY_RELPATHS
from kriya.tools.containment import (
    LAUNCHER_REACHED_MARKER,
    PERSISTENT_DEPENDENCY_CACHE_WRITABLE,
    PROXY_START_FAILED,
    PROXY_START_TIMEOUT,
    TARGET_NOT_STARTED_MARKER,
    BackendUnavailableError,
    ContainmentProfile,
    DependencyCacheError,
    FiniteLaunchStage,
    HostWriterIdentityRefused,
    NetworkAuthority,
    PreparedContainment,
    ProxyStartError,
    build_restricted_env,
    current_launch_deadline,
    host_writer_identity,
    require_single_environment_source,
)
from kriya.tools.dependency_cache import is_ephemeral_cache
from kriya.tools.git_metadata import CONTAINER_GIT_METADATA
from kriya.tools.process import ProcessResult
from kriya.tools.toolchain_identity import ToolchainIdentity, ToolchainMismatchError

logger = logging.getLogger(__name__)

_CONTAINER_WORKSPACE = "/kriya/workspace"
# The path every contained command sees its workspace at: a tool that prints absolute paths (checkstyle's parser) names files under it
# (MAVEN-CHECKSTYLE-PARSE-NO-DIAGNOSTICS-001, kriya/tools/dependency_execution.py maps it back to the gate tree).
CONTAINER_WORKSPACE_MOUNT = _CONTAINER_WORKSPACE
# PRD-031A: a pinned tool image reference - repository@sha256:<64 hex>.
_PINNED_IMAGE_RE = re.compile(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}")
_CONTAINER_TEMP = "/kriya/tmp"
_CONTAINER_CACHE_PREFIX = "/kriya/cache"

# Fixed, backend-internal choices with no security meaning of their own -
# NOT ContainmentProfile fields (the profile stays tool/mechanism-agnostic;
# these are purely "which image has the right toolchain preinstalled").
# Overridable via env var for a repo that needs a different pinned image,
# without adding new ContainmentProfile/AutonomyConfig surface this pass.
# Read ONCE, at import (as before D3), through CONFIG's environment reader.
_DEFAULT_IMAGE = oci_image("KRIYA_OCI_IMAGE", "debian:bookworm-slim")
_MAVEN_IMAGE = oci_image("KRIYA_OCI_MAVEN_IMAGE", "maven:3.9-eclipse-temurin-21")
_GRADLE_IMAGE = oci_image("KRIYA_OCI_GRADLE_IMAGE", "gradle:8-jdk21")
_PYTHON_IMAGE = oci_image("KRIYA_OCI_PYTHON_IMAGE", "python:3.12-slim")

# A fixed PID cap (fork-bomb backstop) - Task B asks for a "process/PID
# limit" but ContainmentProfile has no field for it (not a per-caller
# policy decision the way network/cpu/memory are); a single conservative
# constant here is the narrowest way to provide it without redesigning
# the profile.
_PIDS_LIMIT = "256"

# Coarse rate cap for cpu_seconds (see OCIContainmentBackend.prepare's own
# comment) plus the tmpfs scratch size bound.
_CPU_RATE_CAP = "2"
_TMPFS_SIZE = "512m"

# Never forwarded into the container even when present in a caller's own
# env_allowlist (SEC-001-P6, found live 2026-09-11 - see prepare()'s own
# comment at the forwarding loop for the incident this closes): every one
# of these is a real HOST FILESYSTEM PATH in AutonomyConfig's own packaged
# `sandbox_env_allowlist` default, written for host-mode execution - under
# containment, the image itself already provides a correct value for each
# (HOME=/root, JAVA_HOME=<image's own JDK>, etc.), and the host's own
# value can only ever be wrong there.
_HOST_ONLY_ENV_VARS = frozenset({
    "PATH", "HOME", "TMPDIR", "TEMP", "TMP",
    "JAVA_HOME", "M2_HOME", "GRADLE_HOME", "VIRTUAL_ENV", "PYTHONPATH",
})


_MAVEN_EXE_RE = re.compile(r"\b(mvn|mvnw|javac|java|jar)\b")
_PYTHON_EXE_RE = re.compile(r"\b(python3?|pytest|pip3?)\b")

_ATTESTED_TOOLCHAINS: Dict[Tuple[str, str, Optional[str]], str] = {}

# Public (not underscore-prefixed) - kriya/tools/dependency_execution.py
# imports these directly so its own `--dest`/`--find-links` flags always
# agree with wherever THIS module actually mounts the cache, rather than
# two modules each hard-coding the same path string and risking drift.
#
# SEC-006 (2026-09-12): relocated from /root/.m2 and /root/.cache/pip.
# `/root` is mode 0700 - unreachable to the non-root UID acquisition now
# drops privileges to (empirically confirmed during design investigation:
# a non-root user cannot even traverse into /root regardless of ownership
# on a subdirectory beneath it). /kriya/cache/* lives entirely under this
# module's own explicit mount tree, which the setup script chmods
# world-writable before dropping privileges.
MAVEN_CACHE_MOUNT = "/kriya/cache/m2"
# D2 S3: where the project venv (an execution-environment input of the ORIGIN tree, hoisted outside every gate view) appears inside the workspace.
VENV_CONTAINER_PATH = f"{_CONTAINER_WORKSPACE}/{WORKSPACE_ANCHOR_RELPATH}/venv"
PIP_CACHE_MOUNT = "/kriya/cache/pip"
# GRADLE-WRAPPER-CONTAINMENT-001: the Kriya-managed Gradle user home
# (wrapper distributions under wrapper/dists, dependency/plugin caches under
# caches) - Gradle finds it through GRADLE_USER_HOME, never through the
# forced user.home (/kriya/tmp, an empty tmpfs).
GRADLE_CACHE_MOUNT = "/kriya/cache/gradle"


# A non-root container user has no passwd entry in the image: its HOME is
# the scratch tmpfs it owns, and the JVM's user.home (otherwise "?", which
# Maven resolves relative to the workspace) and the Maven image entrypoint's
# MAVEN_CONFIG (otherwise /root/.m2) point there too.
_NON_ROOT_HOME = _CONTAINER_TEMP


def _non_root_home_env(env: Dict[str, str]) -> Dict[str, str]:
    java_options = " ".join(filter(None, (env.get("JAVA_TOOL_OPTIONS", "").strip(), f"-Duser.home={_NON_ROOT_HOME}")))
    return {"HOME": _NON_ROOT_HOME, "MAVEN_CONFIG": f"{_NON_ROOT_HOME}/.m2", "JAVA_TOOL_OPTIONS": java_options}


def _require_ephemeral_writable_caches(profile: ContainmentProfile) -> None:
    """R3, the invariant at the one place mounts are decided: a dependency cache mounted WRITABLE into a container is a verification scope's ephemeral
    one (kriya/tools/dependency_cache.py), never a persistent directory. Refused before any docker resource exists."""
    if not profile.dependency_cache_writable:
        return
    for path in profile.dependency_cache_paths:
        if not is_ephemeral_cache(os.path.abspath(path)):
            raise DependencyCacheError(
                PERSISTENT_DEPENDENCY_CACHE_WRITABLE,
                f"{path!r} is not an ephemeral dependency cache of a verification scope; a persistent dependency directory is never mounted writable "
                "into candidate-controlled execution")


def bind_mount_args(host_path: str, container_path: str, *, writable: bool) -> List[str]:
    """PLAT-OCI-MOUNT-SYNTAX-001 (PLAT-013, BACKEND-READINESS-004): one bind
    mount as ``--mount type=bind,src=...,dst=...[,readonly]`` - the form whose
    fields are named, so a host path carrying ``:`` (a Windows drive letter,
    any colon on POSIX) is never split as ``-v host:container:mode`` would
    split it. The ``--mount`` syntax is CSV, so a path carrying ``,`` cannot
    be expressed at all: refused, typed, never mangled."""
    for label, value in (("host", host_path), ("container", container_path)):
        if "," in value:
            raise BackendUnavailableError(
                f"MOUNT_PATH_NOT_EXPRESSIBLE: the {label} path {value!r} contains ',' which the OCI --mount syntax "
                "cannot carry; move the workspace or cache to a path without a comma")
    spec = f"type=bind,src={host_path},dst={container_path}" + ("" if writable else ",readonly")
    return ["--mount", spec]


def dangling_gitfile_mask(workspace_host: str) -> List[str]:
    """Docker args hiding a git *file* at the workspace root whose ``gitdir:``
    resolves outside the workspace mount (a git worktree's pointer to its
    repository - Kriya's candidate trees are worktrees). Inside the container
    that pointer dangles, and tools that would build fine without git fail on
    it instead: git-commit-id-maven-plugin aborted spring-petclinic ("Could
    not get HEAD Ref") despite the project's own failOnNoGitDirectory=false.
    Masking it with an empty read-only file makes the tree read as "no
    repository" - it removes a broken path, it grants no access. A real
    ``.git`` directory, or a gitfile pointing inside the mount, is left as is."""
    gitfile = os.path.join(workspace_host, ".git")
    if not os.path.isfile(gitfile) or os.path.islink(gitfile):
        return []
    try:
        with open(gitfile, "r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline().strip()
    except OSError:
        return []
    if not first.startswith("gitdir:"):
        return []
    target = first[len("gitdir:"):].strip()
    resolved = os.path.realpath(os.path.join(workspace_host, target))
    if path_relation(workspace_host, resolved) is PathRelation.WITHIN:
        return []
    return bind_mount_args("/dev/null", f"{_CONTAINER_WORKSPACE}/.git", writable=False)


def git_metadata_mount_args(profile: ContainmentProfile, workspace_host: str) -> List[str]:
    """OD-1 (BACKEND-FINAL-CLOSURE-005): what the container sees at the
    workspace's ``.git``. With a verified sanitized export bound to the
    profile (kriya/tools/git_metadata.py): read-only, and only that export -
    a worktree's dangling gitfile is masked by the Kriya-owned gitfile that
    points at the export mounted beside the workspace; a real ``.git``
    directory is hidden entirely under the export; a Kriya-owned copy without
    ``.git`` (an authority run) gets the export as its ``.git``. Without an
    export: exactly the pre-existing dangling-gitfile mask, which hides only a
    gitfile pointing OUTSIDE the mount. Without an export, a real ``.git``
    DIRECTORY inside the mounted workspace stays mounted read-write (MEASURED,
    S18-PREFLIGHT.md R22: a ShellTool profile never binds an export and mounts
    the process folder); with an export bound it is hidden under the export.
    Behaviour unchanged here; the claim is corrected (S18)."""
    mount = profile.git_metadata
    if mount is None:
        return dangling_gitfile_mask(workspace_host)
    for host_path in (mount.repo_dir, mount.gitfile_path):
        if not os.path.exists(host_path):
            raise BackendUnavailableError(
                f"GIT_METADATA_EXPORT_MISSING: the bound Git metadata export {host_path!r} does not exist; "
                "refusing to start a container with an unverifiable .git"
            )
    host_git = os.path.join(workspace_host, ".git")
    if os.path.islink(host_git):
        # A symlinked .git is neither a gitfile nor a directory Kriya can reason about (where does it point, what
        # would a mount over the link path do on this Docker?): refused, never guessed (independent review F6).
        raise BackendUnavailableError(
            f"GIT_METADATA_WORKSPACE_GIT_SYMLINK: {host_git!r} is a symbolic link; a workspace whose .git is a "
            "symlink cannot be given the sanitized metadata export - refusing to start the container"
        )
    if os.path.isfile(host_git):
        return (bind_mount_args(mount.gitfile_path, f"{_CONTAINER_WORKSPACE}/.git", writable=False)
                + bind_mount_args(mount.repo_dir, CONTAINER_GIT_METADATA, writable=False))
    return bind_mount_args(mount.repo_dir, f"{_CONTAINER_WORKSPACE}/.git", writable=False)


# --- D2 EXEC-LAYER S1: the authority namespace of a mounted workspace -----------------------------------------------------------------
#
# MEASURED on real Docker (2026-10-24, before this slice): with ``<workspace>`` mounted read-write, a contained workload could rename or replace
# ``.kriya`` (or ``.kriya/control``) and put a forged copy at the original host-visible name, or create ``.kriya/control`` itself where it did
# not exist. A mask over a leaf protects that leaf's contents only; a writable ancestor of a masked path can be renamed away. So a writable
# workspace mount gets (1) the STRUCTURAL ANCHOR - ``.kriya`` bound read-write onto itself, so it is a mount point and its rename, removal and
# replacement fail with EBUSY - and (2) a read-only empty MASK over each protected leaf (``.kriya/control``, ``.kriya/checkpoints``). The anchor
# and the leaves are created/validated on the HOST as real directories owned by this user by this backend before the container starts
# (``ensure_authority_namespace`` -> ``kriya.policy.authority_namespace``): the workload is never the one that creates a
# namespace Kriya will later trust, and a hostile or unusable one (symlink, file, foreign owner) is a typed refusal, not a skipped mask.
_AUTHORITY_STATE_RELPATHS = WORKSPACE_AUTHORITY_RELPATHS  # the canonical protected set owns the names (kriya/policy/protected_authority_paths.py)


def _verify_authority_directory(path: str, code: str) -> None:
    """``path`` must exist as a real directory (``lstat``: a symlink is refused, never followed) owned by this user. Typed refusal otherwise."""
    try:
        info = os.lstat(path)
    except OSError as error:
        raise BackendUnavailableError(
            f"{code}: {path!r} cannot be inspected ({error}); a writable workspace needs its protected directories created on the host "
            "before launch (kriya.policy.authority_namespace)") from error
    if not stat.S_ISDIR(info.st_mode):
        raise BackendUnavailableError(f"{code}: {path!r} is not a real directory (symlink or file)")
    if info.st_uid != platform_services().host_identity.current().uid:  # the platform port: no OS call here
        raise BackendUnavailableError(f"{code}: {path!r} is owned by uid {info.st_uid}, not by this user")


def ensure_authority_namespace(workspace_host: str, *, workspace_writable: bool) -> None:
    """Create on the HOST, and verify, the authority namespace of a WRITABLE workspace mount - the one place every contained launch passes
    through, so no consumer (ShellTool, the validator, MCP, the doctor's probe) can be missed, and a backend that mounts nothing writable
    (the Null backend, a read-only mount) creates nothing. ``kriya.policy.authority_namespace`` owns the creation
    (directories only, ``0700``, never chmod of an existing one, ``lstat`` so a symlink is refused); a symlink, a file, a foreign owner or an
    unwritable workspace is a typed refusal here, before anything is started. The workload is never the one that creates these directories."""
    if not workspace_writable:
        return
    try:
        create_workspace_authority_namespace(workspace_host)
    except AuthorityNamespaceUnsafeError as error:
        raise BackendUnavailableError(f"AUTHORITY_NAMESPACE_UNAVAILABLE: {error}") from error


def workspace_anchor_args(workspace_host: str) -> List[str]:
    """The structural anchor of a writable workspace mount: ``<workspace>/.kriya`` bound READ-WRITE onto itself. A mount point cannot be renamed,
    removed or replaced from inside the container (EBUSY; unmounting needs a capability the container drops), yet ordinary writes under it still
    land on the host. The leaf masks beneath it keep protecting ``control``/``checkpoints``."""
    anchor = os.path.join(workspace_host, WORKSPACE_ANCHOR_RELPATH)
    _verify_authority_directory(anchor, "AUTHORITY_ANCHOR_UNAVAILABLE")
    return bind_mount_args(anchor, f"{_CONTAINER_WORKSPACE}/{WORKSPACE_ANCHOR_RELPATH}", writable=True)


# LINUX-OCI-MASK-READABLE-001: the mask is an EMPTY directory bound read-only over a protected leaf. ``mkdtemp`` makes it 0700 (host user only); a contained process
# that is not that user - a read-only workspace runs as root with ``--cap-drop ALL``, i.e. without CAP_DAC_OVERRIDE - then gets EACCES listing it on native Linux
# bind mounts (Docker Desktop's file sharing hides this on macOS). 0555 lets any contained identity traverse and list the empty mask and nobody write it; it holds
# no authority data, and the host owner can still remove it (removing an entry needs write access to the PARENT, not to the empty directory).
_MASK_DIRECTORY_MODE = 0o555


def authority_state_mask_args(workspace_host: str, *, tmp_root: Optional[str] = None,
                              workspace_writable: bool = False) -> Tuple[List[str], Optional[Callable[[], None]]]:
    """The docker args protecting Kriya's own state inside a mounted workspace, and a cleanup for the scratch directories they use.

    A WRITABLE mount gets the structural anchor first, then an empty read-only scratch directory bound over each protected leaf (each leaf must
    already exist as a real host directory: ``ensure_authority_namespace`` made them so). A READ-ONLY mount gets a mask only over a leaf that exists (hiding
    its content from a reader); a leaf that is not there cannot be created from a read-only mount, and an empty mask over nothing would be
    indistinguishable from "not mounted". Each mask gets its OWN fresh scratch directory."""
    args: List[str] = workspace_anchor_args(workspace_host) if workspace_writable else []
    masked: List[str] = []
    for relpath in _AUTHORITY_STATE_RELPATHS:  # every refusal happens HERE, before the first scratch directory exists: a refusal leaks nothing
        real_path = os.path.join(workspace_host, relpath)
        if workspace_writable:
            _verify_authority_directory(real_path, "AUTHORITY_LEAF_UNAVAILABLE")
        elif not os.path.lexists(real_path):
            continue
        masked.append(relpath)
    scratch_dirs: List[str] = []
    for relpath in masked:
        empty = tempfile.mkdtemp(prefix="kriya-authority-mask-", dir=tmp_root)
        scratch_dirs.append(empty)
        os.chmod(empty, _MASK_DIRECTORY_MODE)
        args += bind_mount_args(empty, f"{_CONTAINER_WORKSPACE}/{relpath}", writable=False)

    def _cleanup_masks() -> None:
        for directory in scratch_dirs:
            shutil.rmtree(directory, ignore_errors=True)

    return args, (_cleanup_masks if scratch_dirs else None)


def _git_metadata_env(profile: ContainmentProfile) -> Dict[str, str]:
    """OD-1: git >= 2.35.2 refuses a repository owned by another uid
    ("dubious ownership") - the bind-mounted export is owned by the host
    user, the build runs as the image's user. The two Kriya paths are marked
    safe through git's own environment-config mechanism (GIT_CONFIG_COUNT),
    never a wildcard, never written into the export."""
    if profile.git_metadata is None:
        return {}
    return {"GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": _CONTAINER_WORKSPACE,
            "GIT_CONFIG_KEY_1": "safe.directory", "GIT_CONFIG_VALUE_1": CONTAINER_GIT_METADATA}


def _select_image_and_cache_mount(command: List[str]) -> Tuple[str, Optional[str]]:
    """Picks a base image (and, for the FIRST declared dependency-cache
    path only, the in-container location the tool actually expects its
    cache at) from the real command about to run - the same "detect from
    real markers, not a guess" spirit `PolymorphicValidator` already uses
    for stack detection, just keyed off argv instead of repo files (this
    module never sees the target repo, only the command).

    Checks argv[0] directly first (validate.py's own real call shape -
    `["mvn", ...]`/`["python3", ...]`), then falls back to a substring
    search over a `/bin/sh -c "..."` wrapper's script text (ShellTool's
    own real call shape) so `sh -c "javac X.java && java X"` still gets a
    JDK-bearing image rather than the toolchain-less default. Falls back
    to the plain default image for anything genuinely unrecognized -
    `/bin/sh` exists on every Debian-family image, so ordinary shell
    commands still work there."""
    exe = os.path.basename(command[0]) if command else ""
    if exe in ("mvn", "mvnw", "mvn.cmd"):
        return _MAVEN_IMAGE, MAVEN_CACHE_MOUNT
    if exe in ("gradle", "gradlew"):
        return _GRADLE_IMAGE, GRADLE_CACHE_MOUNT
    if exe in ("java", "javac", "jar"):
        return _MAVEN_IMAGE, None
    if exe in ("python", "python3", "pytest", "pip", "pip3"):
        return _PYTHON_IMAGE, PIP_CACHE_MOUNT

    script = " ".join(command[2:]) if len(command) >= 3 and command[1] == "-c" else ""
    if script:
        if _MAVEN_EXE_RE.search(script):
            return _MAVEN_IMAGE, MAVEN_CACHE_MOUNT
        if _PYTHON_EXE_RE.search(script):
            return _PYTHON_IMAGE, PIP_CACHE_MOUNT

    return _DEFAULT_IMAGE, None


def _toolchain_cache_mount(identity: ToolchainIdentity) -> Optional[str]:
    if identity.build_tool == "maven":
        return MAVEN_CACHE_MOUNT
    if identity.build_tool == "gradle":
        return GRADLE_CACHE_MOUNT
    if identity.language == "python":
        return PIP_CACHE_MOUNT
    return None


def _gradle_home_env(profile: ContainmentProfile, cache_mount_point: Optional[str]) -> Dict[str, str]:
    """GRADLE-WRAPPER-CONTAINMENT-001: when the profile mounts a Gradle cache
    at GRADLE_CACHE_MOUNT, Gradle (the wrapper included) is told to use it
    as its user home; nothing otherwise."""
    if cache_mount_point == GRADLE_CACHE_MOUNT and profile.dependency_cache_paths:
        return {"GRADLE_USER_HOME": GRADLE_CACHE_MOUNT}
    return {}


class ImageInspectStatus(str, Enum):
    """What ``docker image inspect`` established about a local image. Every
    failure exits 1, so the class comes from Docker's own stderr text
    (measured on Docker 27.5.1); anything unrecognized stays UNKNOWN, never
    "not present"."""

    PRESENT = "PRESENT"
    IMAGE_NOT_FOUND = "IMAGE_NOT_FOUND"
    DAEMON_UNAVAILABLE = "DAEMON_UNAVAILABLE"
    PERMISSION_ERROR = "PERMISSION_ERROR"
    CLIENT_ERROR = "CLIENT_ERROR"
    TIMEOUT = "TIMEOUT"
    UNKNOWN_INSPECT_ERROR = "UNKNOWN_INSPECT_ERROR"
    # IMAGE-INSPECT-FALSE-UNAVAILABLE-001: inspect-by-reference said the image does not exist while Docker's own image listing names it (or names it ambiguously / unreadably, or
    # the listed immutable id then could not be inspected). The two witnesses disagree: the image may exist, so it is neither "absent" (no pull) nor attested.
    IMAGE_WITNESS_CONFLICT = "IMAGE_WITNESS_CONFLICT"


# (stderr fragment, status), checked in order. The running engine's own
# "No such image" answer is the only evidence of absence. Docker Desktop's
# resource saver stops the engine VM after its idle timeout and then
# answers every image inspect from an API cache with a 404 whose message
# the CLI prints JSON-wrapped (``{"message":"No such image: ..."}``) - for
# present and missing images alike (MEASURED, Docker Desktop 27.5.1): that
# answer says nothing about the image.
_CACHED_ENGINE_NOT_FOUND = '{"message":"No such image'
_INSPECT_STDERR_CLASSES: Tuple[Tuple[str, ImageInspectStatus], ...] = (
    (_CACHED_ENGINE_NOT_FOUND, ImageInspectStatus.DAEMON_UNAVAILABLE),
    ("No such image", ImageInspectStatus.IMAGE_NOT_FOUND),
    ("Cannot connect to the Docker daemon", ImageInspectStatus.DAEMON_UNAVAILABLE),
    ("permission denied while trying to connect", ImageInspectStatus.PERMISSION_ERROR),
    ("invalid reference format", ImageInspectStatus.CLIENT_ERROR),
    ("Failed to initialize", ImageInspectStatus.CLIENT_ERROR),
)

_INSPECT_REMEDIATION = {
    ImageInspectStatus.DAEMON_UNAVAILABLE: "Start the Docker daemon (`docker info` must succeed), then re-run.",
    ImageInspectStatus.PERMISSION_ERROR: "Give this user access to the Docker daemon socket, then re-run.",
    ImageInspectStatus.CLIENT_ERROR: "Fix the Docker client configuration (context/DOCKER_HOST) or the image "
                                     "reference, then re-run.",
    ImageInspectStatus.TIMEOUT: "`docker image inspect` timed out; check the Docker daemon's health, then re-run.",
    ImageInspectStatus.UNKNOWN_INSPECT_ERROR: "Inspect the recorded docker stderr, then re-run.",
    ImageInspectStatus.IMAGE_WITNESS_CONFLICT: "`docker image inspect <reference>` and `docker image ls --no-trunc` disagree about this image; Kriya does not pull or "
                                               "rebuild while it may exist locally. Compare the two outputs, restart Docker if they keep disagreeing, then re-run.",
}


@dataclass(frozen=True)
class ImageInspection:
    image: str
    status: ImageInspectStatus
    digest: Optional[str] = None
    exit_code: Optional[int] = None
    stderr: str = ""
    # The first answer when it was re-checked against the running engine
    # (a not-found is never accepted without that check).
    first_answer: Optional[str] = None
    # The presence witness besides inspect-by-reference, when it was consulted: Docker's exact image listing and what it named.
    second_witness: Optional[str] = None

    @property
    def present(self) -> bool:
        return self.status is ImageInspectStatus.PRESENT

    def describe(self) -> str:
        if self.status is ImageInspectStatus.PRESENT:
            return f"image {self.image!r} is present ({self.digest})"
        if self.status is ImageInspectStatus.IMAGE_NOT_FOUND:
            return f"image {self.image!r} is not present locally"
        detail = f": {self.stderr}" if self.stderr else ""
        return f"image {self.image!r} could not be inspected ({self.status.value}){detail}"

    def remediation(self) -> str:
        if self.status is ImageInspectStatus.IMAGE_NOT_FOUND:
            return f"Run: docker pull {self.image}"
        return _INSPECT_REMEDIATION.get(self.status, "")

    def to_evidence(self) -> Dict[str, Any]:
        evidence = {"image": self.image, "status": self.status.value, "digest": self.digest,
                    "exit_code": self.exit_code, "stderr": self.stderr}
        if self.first_answer is not None:
            evidence["first_answer"] = self.first_answer
        if self.second_witness is not None:
            evidence["second_witness"] = self.second_witness
        return evidence


def classify_inspect_failure(stderr: str) -> ImageInspectStatus:
    for fragment, status in _INSPECT_STDERR_CLASSES:
        if fragment in stderr:
            return status
    return ImageInspectStatus.UNKNOWN_INSPECT_ERROR


def inspect_local_image(docker_path: str, image: str, *, timeout: float = 30) -> ImageInspection:
    """Inspect an ALREADY-PRESENT local image without pulling or running
    anything, keeping the failure's real cause (never read as absence).

    A not-found answer (the engine's, or Docker Desktop's cached one while
    its engine VM is stopped) is re-checked once against the running engine
    before it is accepted: ``docker image ls`` is served by the engine and
    wakes a stopped VM (MEASURED), then the image is inspected again.

    IMAGE-INSPECT-FALSE-UNAVAILABLE-001 (MEASURED, Docker Desktop 27.5.1): inspect-by-reference can keep answering "No such image" for an image
    Docker's own listing shows, and ``docker image inspect <immutable id>`` then succeeds. So a still-not-found answer is not proof of absence by
    itself: it is confirmed against the EXACT-reference image listing (``_confirm_absence_with_listing``). Zero listed matches leave the answer as
    it was; exactly one valid full image id is inspected BY THAT ID (the same immutable identity the reference would have given); anything
    else is IMAGE_WITNESS_CONFLICT. A healthy inspect never reaches the listing."""
    first = _inspect_once(docker_path, image, timeout)
    cached_answer = _CACHED_ENGINE_NOT_FOUND in first.stderr
    if first.status is not ImageInspectStatus.IMAGE_NOT_FOUND and not cached_answer:
        return first
    try:
        subprocess.run([docker_path, "image", "ls", "--quiet", image],
                       capture_output=True, timeout=timeout, text=True)
    except (OSError, subprocess.SubprocessError):
        pass  # the re-inspect below reports whatever state the daemon is in
    second = _inspect_once(docker_path, image, timeout)
    answer = ImageInspection(second.image, second.status, second.digest, second.exit_code, second.stderr,
                             first_answer=f"{first.status.value}: {first.stderr}")
    if _reports_no_such_image(answer):
        return _confirm_absence_with_listing(docker_path, image, answer, timeout)
    return answer


_FULL_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_LISTING_FORMAT = "{{.Repository}}\t{{.Tag}}\t{{.ID}}"


def _reports_no_such_image(inspection: ImageInspection) -> bool:
    """The recognized absence condition of inspect-by-reference: the engine's plain answer or Docker Desktop's JSON-wrapped one (both say "No such image")."""
    return (inspection.status in (ImageInspectStatus.IMAGE_NOT_FOUND, ImageInspectStatus.DAEMON_UNAVAILABLE)
            and "No such image" in inspection.stderr)


def _listed_name(image: str) -> Optional[Tuple[str, str]]:
    """(repository, tag) of a plain ``NAME[:TAG]`` reference exactly as ``docker image ls`` prints it; None for a digest-pinned or otherwise unlistable form."""
    if not image or "@" in image or any(character.isspace() for character in image):
        return None
    head, slash, last = image.rpartition("/")
    if ":" in last:
        name, _, tag = last.partition(":")
        return (head + slash + name, tag) if name and tag else None
    return image, "latest"


def _listed_image_ids(listing: str, repository: str, tag: str) -> Optional[set]:
    """The distinct full image ids the listing gives to EXACTLY this repository and tag (equality, never substring or prefix); None when the listing is not
    readable as ``repository<TAB>tag<TAB>id`` lines or an id of a matching line is not a full ``sha256:<64 hex>`` id."""
    ids = set()
    for line in listing.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != 3:
            return None
        if fields[0] == repository and fields[1] == tag:
            if not _FULL_IMAGE_ID.fullmatch(fields[2]):
                return None
            ids.add(fields[2])
    return ids


def _confirm_absence_with_listing(docker_path: str, image: str, answer: ImageInspection, timeout: float) -> ImageInspection:
    """The second presence witness (see ``inspect_local_image``). ``answer`` is returned unchanged when the listing cannot be consulted or lists no match
    (both witnesses then agree, or the existing contract stands); a positive listing is verified by inspecting the listed immutable id."""
    name = _listed_name(image)
    if name is None:
        return answer
    try:
        listing = subprocess.run([docker_path, "image", "ls", "--no-trunc", "--format", _LISTING_FORMAT],
                                 capture_output=True, timeout=timeout, text=True)
    except (OSError, subprocess.SubprocessError):
        return answer
    if listing.returncode != 0:
        return answer

    def conflict(why: str) -> ImageInspection:
        return ImageInspection(image, ImageInspectStatus.IMAGE_WITNESS_CONFLICT, exit_code=answer.exit_code,
                               stderr=f"inspect said: {answer.stderr}; {why}"[:500], first_answer=answer.first_answer, second_witness=why[:300])

    ids = _listed_image_ids(listing.stdout or "", *name)
    if ids is None:
        return conflict("the image listing is malformed or names a partial image id")
    if not ids:
        return answer
    if len(ids) > 1:
        return conflict(f"the image listing names {len(ids)} different images for {image!r}: {sorted(ids)}")
    [image_id] = ids
    by_id = _inspect_once(docker_path, image_id, timeout)
    if by_id.present and by_id.digest == image_id:
        return ImageInspection(image, ImageInspectStatus.PRESENT, digest=image_id, exit_code=0, first_answer=answer.first_answer,
                               second_witness=f"image ls --no-trunc: {image!r} is {image_id}; inspected by that id")
    return conflict(f"the image listing names {image_id} for {image!r} but inspecting that id answered {by_id.status.value}: {by_id.stderr}")


def _inspect_once(docker_path: str, image: str, timeout: float) -> ImageInspection:
    try:
        result = subprocess.run(
            [docker_path, "image", "inspect", image, "--format", "{{.Id}}"],
            capture_output=True, timeout=timeout, text=True,
        )
    except subprocess.TimeoutExpired:
        return ImageInspection(image, ImageInspectStatus.TIMEOUT, stderr=f"no answer within {timeout:g}s")
    except OSError as error:
        return ImageInspection(image, ImageInspectStatus.CLIENT_ERROR, stderr=f"{type(error).__name__}: {error}")
    stderr = (result.stderr or "").strip()[:500]
    if result.returncode != 0:
        return ImageInspection(image, classify_inspect_failure(stderr), exit_code=result.returncode, stderr=stderr)
    digest = result.stdout.strip()
    if not digest.startswith("sha256:"):
        return ImageInspection(image, ImageInspectStatus.UNKNOWN_INSPECT_ERROR, exit_code=0,
                               stderr=stderr or f"unexpected inspect output {digest[:80]!r}")
    return ImageInspection(image, ImageInspectStatus.PRESENT, digest=digest, exit_code=0)


def _inspect_image_digest(docker_path: str, image: str) -> Optional[str]:
    """The content digest, or None whatever the reason (callers that only
    need the digest; diagnostics use ``inspect_local_image``)."""
    return inspect_local_image(docker_path, image).digest


def local_image_inspection(image: str) -> ImageInspection:
    """``inspect_local_image`` with the docker on PATH. Never pulls and never
    runs a container: resume-fingerprint and doctor callers must not change
    what they observe."""
    docker_path = shutil.which("docker")
    if docker_path is None:
        return ImageInspection(image, ImageInspectStatus.CLIENT_ERROR, stderr="docker is not on PATH")
    return inspect_local_image(docker_path, image)


def local_image_content_digest(image: str) -> Optional[str]:
    """The immutable content digest of an ALREADY-PRESENT local image, or
    None when Docker or the image is unavailable."""
    return local_image_inspection(image).digest


def _attest_toolchain_image(
    docker_path: str, image: str, identity: ToolchainIdentity, *, allow_pull: bool,
) -> ToolchainIdentity:
    """Resolve an immutable image digest and prove its runtime before use."""
    inspection = inspect_local_image(docker_path, image)
    if inspection.status is ImageInspectStatus.IMAGE_WITNESS_CONFLICT:
        raise BackendUnavailableError(f"Required toolchain image {image!r} cannot be attested and is not pulled: {inspection.describe()}.")
    digest = inspection.digest
    if digest is None and allow_pull:
        pulled = subprocess.run(
            [docker_path, "pull", image], capture_output=True, timeout=600, text=True,
        )
        if pulled.returncode != 0:
            raise BackendUnavailableError(
                f"Required prebuilt toolchain image {image!r} is unavailable and could not be pulled: "
                f"{pulled.stderr.strip()[:500]}"
            )
        digest = _inspect_image_digest(docker_path, image)
    if digest is None:
        raise BackendUnavailableError(
            f"Required toolchain image {image!r} has no inspectable content digest; refusing verification."
        )
    observed_runtime = _observed_version(docker_path, image, digest, identity, identity.language)
    if not _version_prefix_matches(observed_runtime, identity.runtime_version):
        raise ToolchainMismatchError(
            f"Required {identity.runtime} {identity.runtime_version} does not match image {image!r} "
            f"digest {digest}; observed {observed_runtime or 'unparseable runtime'}."
        )
    if identity.runtime_constraint is not None and not _runtime_satisfies_constraint(identity, observed_runtime):
        raise ToolchainMismatchError(
            f"Image {image!r} digest {digest} provides {identity.runtime} {observed_runtime}, which does not "
            f"satisfy the declared constraint {identity.runtime_constraint!r} ({identity.requirement_source})."
        )
    observed_build_tool = (
        _observed_version(docker_path, image, digest, identity, identity.build_tool)
        if identity.build_tool_version else None
    )
    if identity.build_tool_version and not _version_prefix_matches(observed_build_tool, identity.build_tool_version):
        raise ToolchainMismatchError(
            f"Required {identity.build_tool} {identity.build_tool_version} does not match image "
            f"{image!r} digest {digest}; observed {observed_build_tool or 'unparseable build tool'}."
        )
    return identity.with_runtime_evidence(
        image_digest=digest, observed_runtime_version=observed_runtime or "",
        observed_build_tool_version=observed_build_tool,
    )


def _version_prefix_matches(observed: Optional[str], declared: str) -> bool:
    """``observed`` (e.g. "3.12.7", "8.10.2", "17") is at the declared
    granularity or finer: "3.12" matches "3.12.7", never "3.1"."""
    if not observed:
        return False
    return observed.split(".")[:len(declared.split("."))] == declared.split(".")


def _runtime_satisfies_constraint(identity: ToolchainIdentity, observed: Optional[str]) -> bool:
    from kriya.tools.toolchain_identity import python_version_satisfies

    parts = (observed or "").split(".")
    if identity.language != "python" or len(parts) != 3 or not all(p.isdigit() for p in parts):
        return False  # the constraint needs an exact version this probe did not yield
    return python_version_satisfies(tuple(int(p) for p in parts), identity.runtime_constraint)


_RUNTIME_PROBES = {
    "java": ("java", ["-version"], re.compile(r'version\s+"(?:1\.)?(\d+)')),
    "python": ("python3", ["--version"], re.compile(r"Python\s+(\d+\.\d+(?:\.\d+)?)")),
}
_BUILD_TOOL_PROBES = {
    "maven": ("mvn", re.compile(r"Apache Maven\s+(\d+(?:\.\d+)*)")),
    "gradle": ("gradle", re.compile(r"Gradle\s+(\d+(?:\.\d+)*)")),
}


def _observed_version(
    docker_path: str, image: str, digest: str, identity: ToolchainIdentity, component: Optional[str],
) -> str:
    """The version of ``component`` (the runtime language, or the build
    tool) that one image content digest really contains, observed by running
    the image's own executable. Cached per content digest: the same bytes
    always contain the same tools. Java reports its feature release ("8" for
    1.8.0_x), Python its full X.Y.Z."""
    key = (image, digest, component)
    if key in _ATTESTED_TOOLCHAINS:
        return _ATTESTED_TOOLCHAINS[key]
    if component in _RUNTIME_PROBES:
        entrypoint, args, pattern = _RUNTIME_PROBES[component]
        timeout, label = 60, identity.runtime
    elif component in _BUILD_TOOL_PROBES:
        entrypoint, pattern = _BUILD_TOOL_PROBES[component]
        args, timeout, label = ["--version"], 120, component
    else:
        raise BackendUnavailableError(f"No OCI toolchain attestation exists for {component!r}.")
    probe = subprocess.run(
        # By content digest, so the probe observes exactly the bytes that
        # later run (the tag could be re-pointed mid-attestation).
        [docker_path, "run", "--rm", "--entrypoint", entrypoint, digest] + args,
        capture_output=True, timeout=timeout, text=True,
    )
    output = (probe.stdout + "\n" + probe.stderr).strip()
    match = pattern.search(output)
    if probe.returncode != 0 or not match:
        raise ToolchainMismatchError(
            f"Required {label} does not match image {image!r} digest {digest}: could not observe it "
            f"({output[:500]})."
        )
    _ATTESTED_TOOLCHAINS[key] = match.group(1)
    return match.group(1)


# --- SEC-006: registry-scoped egress (DEPENDENCY_REGISTRY_ONLY) ---

_PROXY_PORT = 3128
_PROXY_BASE_IMAGE = "debian:bookworm-slim"
_PROXY_IMAGE_TAG = "kriya-acq-proxy-base:1"
_PROXY_DOCKERFILE = f"""FROM {_PROXY_BASE_IMAGE}
RUN apt-get update -qq \\
    && apt-get install -qq -y --no-install-recommends squid netcat-openbsd \\
    && rm -rf /var/lib/apt/lists/*
"""

# Baked into a derived acquisition image (never installed at container-run
# time) - installing at run time would require network access BEFORE the
# firewall is applied, which this design deliberately avoids entirely
# rather than accepting as a trusted-setup-only exception. `util-linux`
# provides `setpriv`; on every base image used here it is already part of
# the minimal base install, but pinning it explicitly keeps this module's
# own requirement visible rather than implicit.
_ACQUISITION_TOOLS_DOCKERFILE = """FROM {base_image}
RUN apt-get update -qq \\
    && apt-get install -qq -y --no-install-recommends iptables iproute2 util-linux netcat-openbsd \\
    && rm -rf /var/lib/apt/lists/*
"""

_SETUP_FAILURE_EXIT_CODE = 97
_SETUP_FAILURE_MARKER = "KRIYA_CONTAINMENT_SETUP_FAILED:"
_STEP_MARKER_RE = re.compile(r"KRIYA_STEP_([A-Z_]+)=(\S+)")

# SEC-008 (2026-09-12): the untrusted acquisition command runs as the
# REAL host-owning UID/GID of the bind-mounted content (computed in
# `_prepare_registry_scoped` via `os.stat`/`os.getuid()`/`os.getgid()` -
# never a fixed constant), NOT a fixed arbitrary UID. This is what makes
# non-root acquisition able to write into the bind-mounted workspace/
# cache trees WITHOUT ever touching a single host file's mode or
# ownership bit: on a real Linux bind mount (native Linux/CI - the same
# inode, real POSIX DAC enforcement), a container process only gets
# owner-level write access if its UID actually matches the file's real
# owning UID - so the container must adapt TO that ownership, not the
# other way around (this risk's own stated invariant). Confirmed
# empirically on this macOS Docker Desktop host too (`--user <real-uid>`
# gets owner-level access to files as restrictive as mode 700/600) -
# though also confirmed that this platform's virtiofs bind-mount
# implementation does not enforce ANY per-UID restriction on arbitrary,
# non-matching container UIDs either (a real, live platform difference,
# not assumed) - so host-UID-matching is the one strategy proven correct
# on the strict platform (native Linux) and never observed to break on
# the loose one (macOS Docker Desktop).
_SETUP_SCRIPT_TEMPLATE = r"""#!/bin/sh
set -e
FAIL() {
  echo "KRIYA_CONTAINMENT_SETUP_FAILED: $1" >&2
  exit 97
}

PROXY_IP="__PROXY_IP__"
PROXY_PORT="__PROXY_PORT__"

# --- Step 1: establish proxy connectivity (network still fully open) ---
i=0
until nc -z -w1 "$PROXY_IP" "$PROXY_PORT" 2>/dev/null; do
  i=$((i + 1))
  if [ "$i" -ge 20 ]; then FAIL "proxy $PROXY_IP:$PROXY_PORT unreachable after 20 attempts"; fi
  sleep 0.5
done
echo "KRIYA_STEP_PROXY_CONNECT=OK"

# --- Steps 2-3: network-layer default-deny, loopback + proxy only ---
iptables -F
iptables -X 2>/dev/null || true
iptables -P INPUT DROP
iptables -P FORWARD DROP
iptables -P OUTPUT DROP
iptables -A OUTPUT -o lo -d 127.0.0.1 -j ACCEPT
iptables -A INPUT -i lo -s 127.0.0.1 -j ACCEPT
iptables -A OUTPUT -p udp --dport 53 -j DROP
iptables -A OUTPUT -p tcp --dport 53 -j DROP
iptables -A INPUT -m state --state ESTABLISHED,RELATED -j ACCEPT
iptables -A OUTPUT -d "$PROXY_IP" -p tcp --dport "$PROXY_PORT" -j ACCEPT
if ! iptables -C OUTPUT -d "$PROXY_IP" -p tcp --dport "$PROXY_PORT" -j ACCEPT 2>/dev/null; then
  FAIL "firewall rule verification failed - proxy ACCEPT rule not present after insert"
fi
echo "KRIYA_STEP_FIREWALL=OK"

# --- Step 4: explicitly close IPv6 ---
V6_ALL=$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo unknown)
V6_DEFAULT=$(cat /proc/sys/net/ipv6/conf/default/disable_ipv6 2>/dev/null || echo unknown)
V6_VERIFIED=0
if [ "$V6_ALL" = "1" ] && [ "$V6_DEFAULT" = "1" ] && ! ip -6 addr show 2>/dev/null | grep -q "inet6 "; then
  V6_VERIFIED=1
fi
if [ "$V6_VERIFIED" = "1" ]; then
  echo "KRIYA_STEP_IPV6_DISABLE=OK"
else
  if ! ip6tables -P OUTPUT DROP 2>/dev/null; then
    FAIL "IPv6 could not be structurally closed: disable_ipv6 sysctl unverified and ip6tables unavailable"
  fi
  ip6tables -F 2>/dev/null || true
  ip6tables -P INPUT DROP
  ip6tables -P OUTPUT DROP
  ip6tables -P FORWARD DROP
  echo "KRIYA_STEP_IPV6_DISABLE=OK_VIA_IP6TABLES"
fi

# --- Step 5: verify enforcement (live self-test, not an assumption) ---
if nc -z -w2 1.1.1.1 80 2>/dev/null; then
  FAIL "enforcement self-test failed: direct IPv4 egress to 1.1.1.1:80 succeeded"
fi
if nc -6 -z -w2 2606:4700:4700::1111 443 2>/dev/null; then
  FAIL "enforcement self-test failed: direct IPv6 egress succeeded"
fi
if ! nc -z -w2 "$PROXY_IP" "$PROXY_PORT" 2>/dev/null; then
  FAIL "enforcement self-test failed: proxy no longer reachable after firewall setup"
fi
echo "KRIYA_STEP_SELFTEST=OK"

# --- Step 6: prepare for privilege drop ---
# /kriya/tmp is this container's OWN tmpfs (never host-mounted storage -
# see OCIContainmentBackend.prepare's own --tmpfs flag), so creating/
# chmod-ing a fresh directory under it is ordinary container-internal
# scratch-space setup, not a host filesystem mutation of any kind - SEC-008
# only prohibits mutating HOST bind-mounted content's ownership/mode.
mkdir -p /kriya/tmp/acqhome
chmod 0777 /kriya/tmp/acqhome

# Maven's own resolver-transport-http does NOT reliably honor
# http.proxyHost/https.proxyHost JVM system properties (confirmed
# empirically, 2026-09-12: MAVEN_OPTS alone still produced a direct
# java.net.UnknownHostException for the registry host - the JVM never
# even attempted to route through the proxy). Maven's OWN documented,
# reliable proxy mechanism is settings.xml's <proxies> block - written
# here, as root, to the image's GLOBAL settings.xml (found from `mvn
# --version`'s own "Maven home" - conditional on the directory existing,
# a no-op for non-Maven images) so no caller-side `-s`/argv change is
# needed. Deliberately NO <mirrors>/<repositories> override: this only
# ever tells Maven HOW to reach a host, never WHICH hosts exist - a
# hostile pom.xml's own <repository> declaration still resolves to
# whatever real host it names, which the firewall+proxy ACL then allows
# or denies exactly as for any other destination (SEC-006 invariant:
# repository content cannot enlarge authority).
if [ -d /usr/share/maven/conf ]; then
  cat > /usr/share/maven/conf/settings.xml <<EOF
<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">
  <proxies>
    <proxy>
      <id>kriya-registry-proxy</id>
      <active>true</active>
      <protocol>http</protocol>
      <host>$PROXY_IP</host>
      <port>$PROXY_PORT</port>
      <nonProxyHosts></nonProxyHosts>
    </proxy>
  </proxies>__MIRRORS__
</settings>
EOF
fi
echo "KRIYA_STEP_PRIVDROP=OK"

export HOME=/kriya/tmp/acqhome
export http_proxy="http://$PROXY_IP:$PROXY_PORT"
export https_proxy="http://$PROXY_IP:$PROXY_PORT"
export HTTP_PROXY="$http_proxy"
export HTTPS_PROXY="$https_proxy"
export MAVEN_OPTS="-Dhttp.proxyHost=$PROXY_IP -Dhttp.proxyPort=$PROXY_PORT -Dhttps.proxyHost=$PROXY_IP -Dhttps.proxyPort=$PROXY_PORT -Dhttp.nonProxyHosts="
# GRADLE-WRAPPER-CONTAINMENT-001: the Gradle wrapper downloads its
# distribution from its own JVM (java.net, honours the proxy system
# properties - JAVA_TOOL_OPTIONS reaches that JVM before any Gradle
# code runs) and Gradle's dependency/plugin resolution reads the same
# properties from GRADLE_OPTS. HOW to reach a host only; WHICH hosts
# exist stays the firewall+proxy ACL's decision, exactly as for Maven.
export GRADLE_OPTS="$MAVEN_OPTS"
export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:-} $MAVEN_OPTS"

# --- Step 7: execute the untrusted acquisition command - non-root, no
# NET_ADMIN, running as the REAL host-owning identity of the bind-mounted
# content (SEC-008) so it can write there without any host permission
# change at all.
exec setpriv --reuid=__ACQ_UID__ --regid=__ACQ_GID__ --clear-groups --no-new-privs -- "$@"
"""


class RegistryAcquisitionSetupError(BackendUnavailableError):
    """A `NetworkAuthority.DEPENDENCY_REGISTRY_ONLY` acquisition container's
    own trusted-setup script (root, running BEFORE the untrusted command)
    could not establish or verify proxy connectivity / the firewall /
    IPv6 closure / privilege drop - raised by
    `finalize_registry_acquisition_result`, which every acquisition call
    site must invoke right after `controller.run()` returns. Deliberately
    a `ContainmentSetupError` subclass, never surfaced as an ordinary
    command failure - a caller must fail the acquisition closed, not
    retry it as if it were a missing-dependency/offline-mode failure."""


def compute_authority_id(hosts: Tuple[str, ...], registry_mirror: Optional[str] = None) -> str:
    """Canonical identity for a set of authorized registry hosts - used
    for observability/labeling only (docker labels, log lines), NEVER for
    infrastructure reuse/refcounting across runs (SEC-006's own explicit
    instruction: no global union ACL, no authority-keyed shared proxy).
    Each real acquisition run still gets its own fresh proxy/network
    regardless of whether another concurrent run shares the same
    authority_id - see `_prepare_registry_scoped`."""
    canonical = ",".join(sorted({h.strip().lower().rstrip(".") for h in hosts if h.strip()}))
    if registry_mirror is not None:  # unset -> the exact identity as before the mirror seam existed
        canonical += f"|mirror={registry_mirror}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _acquisition_image_tag(base_image: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "-", base_image)
    return f"kriya-acq-tools--{safe}:1"


def _ensure_image(docker_path: str, tag: str, dockerfile: str, *, purpose: str) -> None:
    """Idempotent: builds `tag` from `dockerfile` (piped via stdin - no
    local build context needed, nothing here ever COPY/ADDs a local
    file) only if it doesn't already exist locally. A build failure fails
    the whole acquisition CLOSED (`BackendUnavailableError`, host-side,
    before any container is spawned) - never falls back to running the
    untrusted command in a toolless image or without the firewall
    tooling this image exists to provide."""
    inspection = inspect_local_image(docker_path, tag, timeout=10)
    if inspection.present:
        return
    if inspection.status is ImageInspectStatus.IMAGE_WITNESS_CONFLICT:
        raise BackendUnavailableError(f"The {purpose} image {tag!r} is not rebuilt: {inspection.describe()}.")
    build = subprocess.run(
        [docker_path, "build", "-q", "-t", tag, "-"],
        input=dockerfile, capture_output=True, timeout=300, text=True,
    )
    if build.returncode != 0:
        raise BackendUnavailableError(
            f"Failed to build the {purpose} image {tag!r} required for "
            f"NetworkAuthority.DEPENDENCY_REGISTRY_ONLY: {build.stderr.strip()[:800]}"
        )


_NET_ADMIN_AVAILABLE: Optional[bool] = None


def _check_net_admin_available(docker_path: str, acquisition_image: str) -> None:
    """A capability/setup check this module can run entirely host-side,
    before any real acquisition container starts (fail closed BEFORE
    spawn, not after a confusing in-container failure). Some restricted
    CI/container runtimes accept `--cap-add=NET_ADMIN` on `docker run` and
    then still deny the actual `iptables` syscalls - this probes the real
    capability, not just whether the flag was accepted. Cached
    module-wide (NET_ADMIN availability is a property of the docker
    daemon/host, not of any specific profile/run) so this ~1s probe only
    ever runs once per process lifetime, not once per acquisition call."""
    global _NET_ADMIN_AVAILABLE
    if _NET_ADMIN_AVAILABLE is True:
        return
    probe = subprocess.run(
        [
            docker_path, "run", "--rm", "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
            "--security-opt", "no-new-privileges", acquisition_image, "iptables", "-L", "-n",
        ],
        capture_output=True, timeout=30,
    )
    if probe.returncode != 0:
        _NET_ADMIN_AVAILABLE = False
        raise BackendUnavailableError(
            "NetworkAuthority.DEPENDENCY_REGISTRY_ONLY requires real CAP_NET_ADMIN capability "
            "for the acquisition container's own firewall setup, but a live probe "
            "(`docker run --cap-add=NET_ADMIN ... iptables -L -n`) failed even though the "
            "capability flag was accepted - this docker runtime denies the underlying syscall "
            f"(common on some restricted/rootless CI runtimes): {probe.stderr.decode(errors='replace')[:500]}"
        )
    _NET_ADMIN_AVAILABLE = True


def _render_squid_conf(hosts: Tuple[str, ...]) -> str:
    """Hostname ACL, not resolved-IP - the design investigation's own
    empirical finding: Maven Central/PyPI both terminate at CDN edges with
    large, rotating IP ranges, so a static IP allowlist would be fragile/
    unsafe (this risk's own explicit instruction). `dstdomain` with an
    EXACT hostname (no leading dot) matches that host only, never a
    wildcard subtree - matches AutonomyConfig's own validator, which
    already rejects wildcard/leading-dot entries before they ever reach
    here. Default-deny, no unrestricted CONNECT: only `kriya_allowed`
    hosts are ever permitted for either plain HTTP or HTTPS CONNECT."""
    host_list = " ".join(hosts)
    return (
        f"http_port {_PROXY_PORT}\n"
        f"acl kriya_allowed dstdomain {host_list}\n"
        "http_access allow kriya_allowed\n"
        "http_access deny all\n"
        "cache deny all\n"
        # Squid drops privileges internally to the 'proxy' user
        # (cache_effective_user) and refuses outright to run as root
        # (confirmed empirically: `stdio:/dev/stdout`/`stdio:/dev/stderr`
        # both fail with "Permission denied" since /dev/std{out,err}
        # inside the container are root-owned, and forcing
        # cache_effective_user=root makes squid itself refuse to start
        # with "Don't run Squid as root!"). /var/log/squid/ is already
        # proxy:proxy-owned by the package install, so real log FILES
        # there work - `cleanup()` reads access.log via `docker exec cat`
        # (not `docker logs`) for denied-hostname observability. Default
        # squid access-log format for CONNECT already carries only
        # `host:port` (no path/query); plain HTTP GET lines can carry a
        # full URL including query string - `_extract_denied_hosts` below
        # only ever extracts the HOST, never forwards the raw log line.
        "access_log stdio:/var/log/squid/access.log\n"
        "cache_log /var/log/squid/cache.log\n"
    )


def _mirror_host_gateway_args(registry_mirror: Optional[str]) -> List[str]:
    """Only when the operator's mirror is served by the Docker HOST under the conventional name ``host.docker.internal``: Docker Desktop resolves that name by
    itself; Docker Engine on Linux only with ``host-gateway`` on the container that resolves it (the proxy - it is the only container that connects to the mirror).
    Nothing is added for any other configuration."""
    if registry_mirror is not None and _mirror_host(registry_mirror) == "host.docker.internal":
        return ["--add-host", "host.docker.internal:host-gateway"]
    return []


def _container_ip(docker_path: str, container_name: str, network_name: str) -> str:
    inspect = subprocess.run(
        [docker_path, "inspect", container_name, "--format",
         f'{{{{(index .NetworkSettings.Networks "{network_name}").IPAddress}}}}'],
        capture_output=True, timeout=10, text=True,
    )
    ip = inspect.stdout.strip()
    if inspect.returncode != 0 or not ip:
        raise BackendUnavailableError(
            f"Could not determine the proxy container's IP address on network "
            f"{network_name!r}: {inspect.stderr.strip()[:300]}"
        )
    return ip


_DENIED_LOG_RE = re.compile(r"TCP_DENIED\S*\s+\d+\s+(?:CONNECT|GET|POST|HEAD)\s+(\S+)")


def _extract_denied_hosts(proxy_log: str) -> List[str]:
    """Host-only extraction (never the raw log line/full URL) - a plain
    HTTP GET's logged target can carry a query string, which is not
    guaranteed secret-free; only the hostname is ever surfaced."""
    hosts = set()
    for m in _DENIED_LOG_RE.finditer(proxy_log):
        target = m.group(1)
        host = target.split("/", 1)[0].split(":", 1)[0]
        if host:
            hosts.add(host)
    return sorted(hosts)


_MIRROR_FOR_SCRIPT = re.compile(
    r"https?://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~-]*)*"
)  # the closed grammar of AutonomyConfig.acquisition_registry_mirror, re-checked here: the value is expanded by a ROOT shell heredoc and written as XML


def _mirror_host(mirror: str) -> str:
    return mirror.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0].lower()


def _render_mirrors_block(registry_mirror: Optional[str]) -> str:
    """The standard Maven <mirror> for Maven Central, or "" (then the rendered script is byte-identical to before the seam existed).
    ``mirrorOf: central`` only: a pom's own <repository> still resolves to the host it names, which the proxy ACL allows or denies (SEC-006).
    The mirror's id is ``central`` ON PURPOSE (MEASURED 2026-11-02): Maven records the id of the repository an artifact came from (``_remote.repositories``), and the
    OFFLINE execution phase - which has no network and no mirror - only accepts an artifact "cached from" an id available in its build context, i.e. ``central``;
    any other id makes every acquired artifact unusable offline (MAVEN_ACQUISITION_INCOMPLETE)."""
    if registry_mirror is None:
        return ""
    well_formed = _MIRROR_FOR_SCRIPT.fullmatch(registry_mirror) is not None and ".." not in registry_mirror
    port = registry_mirror.split("://", 1)[1].split("/", 1)[0].partition(":")[2] if well_formed else ""
    if not well_formed or (port and not 0 < int(port) < 65536):
        raise BackendUnavailableError(f"registry mirror {registry_mirror!r} is not a valid acquisition mirror URL - refusing to render it into the trusted setup script.")
    return (
        "\n  <mirrors>\n    <mirror>\n      <id>central</id>\n      <mirrorOf>central</mirrorOf>\n"
        f"      <url>{registry_mirror}</url>\n    </mirror>\n  </mirrors>"
    )


def _render_setup_script(proxy_ip: str, acquisition_uid: int, acquisition_gid: int, registry_mirror: Optional[str] = None) -> str:
    return (
        _SETUP_SCRIPT_TEMPLATE
        .replace("__MIRRORS__", _render_mirrors_block(registry_mirror))
        .replace("__PROXY_IP__", proxy_ip)
        .replace("__PROXY_PORT__", str(_PROXY_PORT))
        .replace("__ACQ_UID__", str(acquisition_uid))
        .replace("__ACQ_GID__", str(acquisition_gid))
    )


def _resolve_acquisition_identity(workspace_host: str, cache_hosts: List[str]) -> Tuple[int, int]:
    return resolve_host_writer_identity(
        [workspace_host, *cache_hosts], purpose="NetworkAuthority.DEPENDENCY_REGISTRY_ONLY acquisition",
    )


def resolve_host_writer_identity(paths: List[str], *, purpose: str) -> Tuple[int, int]:
    """SEC-008: the acquisition process's UID/GID must match the REAL
    host-owning identity of every bind-mounted path it needs to write to
    - never a fixed/arbitrary value, and never accompanied by a host
    permission/ownership change. Uses HostIdentityPort (POSIX: `os.getuid()`/`os.getgid()`, the
    Kriya PROCESS's own real identity - the same identity that created
    the workspace/cache directories via plain `os.makedirs` calls
    elsewhere in this codebase) as the candidate identity, then verifies
    it against every mount rather than assuming agreement: a workspace or
    cache path owned by a DIFFERENT real UID than the invoking Kriya
    process would silently produce permission failures inside the
    container that look like ordinary command failures, not a containment
    issue - checked here, host-side, so a mismatch fails closed with a
    clear message instead.

    Fails closed if the identity resolves to UID 0 (root) - matching
    "root" would mean running the untrusted command AS root, which the
    non-root invariant forbids outright; there is no safe identity to
    adapt to in that case (a real, narrow deployment constraint: Kriya
    itself running as root makes registry-scoped acquisition unusable,
    not a bug to work around here)."""
    try:
        return host_writer_identity(paths)
    except HostWriterIdentityRefused as refusal:
        if refusal.kind == HostWriterIdentityRefused.PRIVILEGED:
            raise BackendUnavailableError(
                f"{purpose} cannot resolve a safe non-root identity - the invoking Kriya process "
                "itself is running as root (uid 0), so matching its real ownership would mean running "
                "the untrusted command as root too, which the non-root invariant forbids. Run Kriya "
                "as a non-root user."
            ) from None
        if refusal.kind == HostWriterIdentityRefused.OWNER_MISMATCH:
            raise BackendUnavailableError(
                f"{purpose}: {refusal.path!r} is owned by uid {refusal.owner_uid}, which does not match the "
                f"invoking Kriya process's own uid {refusal.uid} - refusing to guess an identity that "
                "would either fail to write there or (if it happened to match) unintentionally "
                "impersonate a different real user. Ensure workspace/cache paths are owned by "
                "the user running Kriya."
            ) from None
        raise BackendUnavailableError(f"{purpose}: no trusted host identity is available ({refusal.detail})") from None


def finalize_registry_acquisition_result(result: ProcessResult) -> None:
    """Every `NetworkAuthority.DEPENDENCY_REGISTRY_ONLY` acquisition call
    site (kriya/tools/dependency_execution.py, kriya/tools/validate.py)
    MUST call this immediately after `controller.run()` returns - a
    containment-setup failure inside the acquisition container's own
    trusted setup script is otherwise indistinguishable from an ordinary
    mvn/pip failure (same nonzero returncode shape). Raises
    `RegistryAcquisitionSetupError` (never returns a value) if the
    script's own fixed failure sentinel/exit code is present; otherwise
    logs the setup steps that DID complete, for observability, and
    returns normally."""
    combined = f"{result.stdout}\n{result.stderr}"
    if result.returncode == _SETUP_FAILURE_EXIT_CODE or _SETUP_FAILURE_MARKER in combined:
        reason = "unknown (sentinel exit code seen without a matching failure line)"
        for line in combined.splitlines():
            if _SETUP_FAILURE_MARKER in line:
                reason = line.split(_SETUP_FAILURE_MARKER, 1)[1].strip()
                break
        logger.warning("Registry-scoped acquisition containment setup FAILED: %s", reason)
        raise RegistryAcquisitionSetupError(
            "NetworkAuthority.DEPENDENCY_REGISTRY_ONLY containment setup failed inside the "
            f"acquisition container before the untrusted command could run: {reason}"
        )
    steps = dict(_STEP_MARKER_RE.findall(combined))
    if steps:
        logger.info("Registry-scoped acquisition containment steps completed: %s", steps)


# REPLAY-CONTAINED-NOT-STARTED-001: the finite-command launch stage (kriya.tools.containment.FiniteLaunchStage). It runs AFTER the image entrypoint (both qualified toolchain entrypoints end
# `exec "$@"`) and after the registry-scoped setup script's `setpriv`, so it sees the same container, mounts, working directory, environment and identity as the target would; it needs only
# /bin/sh, which the setup script and every qualified image already require. `exec` replaces the shell, so the EXIT trap can run only when the exec FAILED; it then writes ONE record, on a line of
# its own, carrying a per-call nonce that the target's exec replaces (a started target cannot forge it), and leaves the shell's own exit status untouched. Neither the exit status nor any
# message text is evidence of anything here. (`exec "$@"`, not `exec -- "$@"`: dash reads `--` as the command name.) FINITE-START-PRECONTAINER-REFUSAL-001: before the `exec` it writes ONE nonce-bound
# `reached` record, so a run whose stderr has none never reached the launcher (a refusal before any container existed, an image without /bin/sh) and is NOT a started target.
_FINITE_LAUNCH_SCRIPT = (
    "n=$1; shift\n"
    f"printf \"\\n{LAUNCHER_REACHED_MARKER}%s\\n\" \"$n\" >&2\n"
    f"trap 'kriya_rc=$?; printf \"\\n{TARGET_NOT_STARTED_MARKER}%s\\n\" \"$n\" >&2; exit \"$kriya_rc\"' EXIT\n"
    'exec "$@"\n'
)


def _finite_launch_stage() -> FiniteLaunchStage:
    nonce = secrets.token_hex(16)
    return FiniteLaunchStage(
        prefix=("/bin/sh", "-c", _FINITE_LAUNCH_SCRIPT, "kriya-launch", nonce), marker=f"{TARGET_NOT_STARTED_MARKER}{nonce}",
        reached=f"{LAUNCHER_REACHED_MARKER}{nonce}",
    )


# ------------------------------------------------------------------------------------------------- CONTAINMENT-PROXY-START-TIMEOUT-ORPHAN-001
# The registry proxy is created, then started, as two calls. `docker create` answers at once (MEASURED 127 ms in run 8); `docker start` keeps the
# client-call limit the single `docker run -d` had. When that client call times out the start is INDETERMINATE (the backend still serves it later:
# MEASURED 31.1 s), so the same container is observed - never started again - until it runs, fails, or the launch's own deadline ends.
_PROXY_CLIENT_CALL_SECONDS = 20          # the limit of the former `docker run -d`, unchanged; applies to each of the two calls
_PROXY_STATE_FORMAT = "{{.State.Status}}|{{.State.ExitCode}}|{{.State.Error}}"
_PROXY_STATE_ABSENT = "absent"
_PROXY_OBSERVE_INTERVAL_SECONDS = 0.5     # the readiness probe's own interval


def _proxy_container_state(docker_path: str, proxy_name: str, *, timeout: float) -> Tuple[Optional[str], str]:
    """``(status, detail)`` of the named proxy container. ``status`` is docker's own (created, running, exited, dead, ...), ``absent`` when the
    daemon says there is no such container, or None when the daemon gave no usable answer in time (nothing is known: the caller keeps observing)."""
    try:
        seen = subprocess.run(
            [docker_path, "inspect", "--format", _PROXY_STATE_FORMAT, proxy_name], capture_output=True, timeout=timeout, text=True,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, f"docker inspect gave no answer: {error}"
    if seen.returncode != 0:
        stderr = (seen.stderr or "").strip()
        return (_PROXY_STATE_ABSENT, stderr[:300]) if "no such" in stderr.lower() else (None, f"docker inspect exited {seen.returncode}: {stderr[:300]}")
    status, _, rest = (seen.stdout or "").strip().partition("|")
    exit_code, _, error = rest.partition("|")
    if not status:
        return None, "docker inspect reported no state"
    failed = bool(error.strip()) or exit_code not in ("", "0")
    return status, (f"exit code {exit_code}" + (f", {error.strip()}" if error.strip() else "")) if failed else ""


def _await_indeterminate_proxy_start(docker_path: str, proxy_name: str, deadline: Optional[float]) -> float:
    """After the client-side timeout of `docker start`: observe the SAME container (no second start) until it runs (returns the seconds waited),
    reaches a state it cannot run from (ProxyStartError PROXY_START_FAILED), or ``deadline`` - the launch's own, never one made here - is reached
    (PROXY_START_TIMEOUT). With no deadline there is nothing to wait under: one observation decides."""
    began = time.monotonic()
    while True:
        remaining = None if deadline is None else deadline - time.monotonic()
        status, detail = _proxy_container_state(
            docker_path, proxy_name, timeout=10 if remaining is None else max(1.0, min(10.0, remaining)),
        )
        if status == "running":
            waited = time.monotonic() - began
            logger.warning(
                "CONTAINMENT_PROXY_START_INDETERMINATE resolved: registry proxy %s reached state running %.1fs after its %ds start call timed out "
                "(no second start was issued; the wait is taken off this launch's own timeout)", proxy_name, waited, _PROXY_CLIENT_CALL_SECONDS,
            )
            return waited
        if status is not None and (status != "created" or detail):
            raise ProxyStartError(
                PROXY_START_FAILED,
                f"Failed to start the registry proxy {proxy_name!r}: after its {_PROXY_CLIENT_CALL_SECONDS}s start call timed out the container "
                f"reached state {status!r}{f' ({detail})' if detail else ''}",
            )
        if deadline is None:
            raise ProxyStartError(
                PROXY_START_TIMEOUT,
                f"Failed to start the registry proxy {proxy_name!r}: its start call timed out after {_PROXY_CLIENT_CALL_SECONDS}s and this launch "
                "has no deadline to keep observing it under",
            )
        if time.monotonic() >= deadline:
            raise ProxyStartError(
                PROXY_START_TIMEOUT,
                f"Failed to start the registry proxy {proxy_name!r}: its start call timed out after {_PROXY_CLIENT_CALL_SECONDS}s and the container "
                f"was still not running when this launch's own deadline was reached ({time.monotonic() - began:.1f}s observed; last state "
                f"{status or 'unknown'}{f', {detail}' if detail else ''})",
            )
        time.sleep(_PROXY_OBSERVE_INTERVAL_SECONDS)


def _start_registry_proxy(docker_path: str, proxy_name: str, create_args: List[str], deadline: Optional[float]) -> float:
    """`docker create` then ONE `docker start` of the registry proxy. Returns the seconds spent observing an indeterminate start (0.0 for an
    ordinary one). Every failure is a ProxyStartError; the caller owns the teardown (container first, then network)."""
    try:
        created = subprocess.run(
            [docker_path, "create", "--name", proxy_name, *create_args], capture_output=True, timeout=_PROXY_CLIENT_CALL_SECONDS, text=True,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ProxyStartError(PROXY_START_FAILED, f"Failed to start the registry proxy {proxy_name!r}: docker create gave no answer: {error}") from error
    if created.returncode != 0:
        raise ProxyStartError(
            PROXY_START_FAILED, f"Failed to start the registry proxy {proxy_name!r}: docker create exited {created.returncode}: {created.stderr.strip()[:400]}")
    try:
        started = subprocess.run([docker_path, "start", proxy_name], capture_output=True, timeout=_PROXY_CLIENT_CALL_SECONDS, text=True)
    except subprocess.TimeoutExpired:
        logger.warning(
            "CONTAINMENT_PROXY_START_INDETERMINATE: `docker start %s` gave no answer within %ds; the container is observed, not started again",
            proxy_name, _PROXY_CLIENT_CALL_SECONDS,
        )
        return _await_indeterminate_proxy_start(docker_path, proxy_name, deadline)
    except OSError as error:
        raise ProxyStartError(PROXY_START_FAILED, f"Failed to start the registry proxy {proxy_name!r}: {error}") from error
    if started.returncode != 0:
        raise ProxyStartError(PROXY_START_FAILED, f"Failed to start the registry proxy {proxy_name!r}: {started.stderr.strip()[:400]}")
    return 0.0


def _remove_proxy_then_network(docker_path: str, proxy_name: str, network_name: str) -> List[str]:
    """Teardown after a proxy start that did not succeed: the CONTAINER first, and the network only once the container is known to be gone - a
    start may still be pending in the backend, and a network removed under it leaves an orphan container (run 8). Returns what could not be
    removed (empty = both gone); never raises, never claims a removal it did not see."""
    failures: List[str] = []
    container_gone = False
    try:
        removed = subprocess.run([docker_path, "rm", "-f", proxy_name], capture_output=True, timeout=15, text=True)
        container_gone = removed.returncode == 0 or "no such container" in (removed.stderr or "").lower()
        if not container_gone:
            failures.append(f"docker rm -f {proxy_name} exited {removed.returncode}: {(removed.stderr or '').strip()[:200]}")
    except (OSError, subprocess.TimeoutExpired) as error:
        failures.append(f"docker rm -f {proxy_name} gave no answer: {error}")
    if not container_gone:
        failures.append(f"network {network_name} kept: its proxy container was not removed and its start may still be pending")
        return failures
    try:
        network = subprocess.run([docker_path, "network", "rm", network_name], capture_output=True, timeout=15, text=True)
        if network.returncode != 0:
            failures.append(f"docker network rm {network_name} exited {network.returncode}: {(network.stderr or '').strip()[:200]}")
    except (OSError, subprocess.TimeoutExpired) as error:
        failures.append(f"docker network rm {network_name} gave no answer: {error}")
    return failures


class OCIContainmentBackend:
    """Real containment via `docker run` - filesystem/network/process/
    resource controls actually enforced by the OCI runtime, not by
    best-effort host rlimits (`NullContainmentBackend`'s ceiling)."""

    name = "oci"

    def __init__(self) -> None:
        self._docker_path = shutil.which("docker")

    def _require_docker(self) -> str:
        if not self._docker_path:
            raise BackendUnavailableError(
                "OCIContainmentBackend requires the 'docker' CLI on PATH - none "
                "found. Refusing to run the command uncontained; this is a "
                "backend-unavailable failure, not an ordinary command failure."
            )
        return self._docker_path

    def _probe_daemon(self, docker_path: str) -> None:
        """A profile requiring containment must not silently degrade to
        uncontained execution just because the docker CLI is present but
        the daemon behind it isn't reachable (Docker Desktop not running,
        VM not started, etc.) - `docker run` would otherwise fail LATER as
        an ordinary nonzero-exit-code command failure (Popen itself
        succeeds; only the container fails to start), which a caller could
        misclassify as "the command failed" rather than "containment was
        never established". Probed explicitly, before ever building the
        real run invocation, so that failure surfaces as
        BackendUnavailableError like every other containment-setup
        failure."""
        try:
            result = subprocess.run(
                [docker_path, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True, timeout=10, text=True,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise BackendUnavailableError(f"docker daemon probe failed: {e}") from e
        if result.returncode != 0:
            raise BackendUnavailableError(
                f"docker daemon is not reachable (docker info exited "
                f"{result.returncode}): {result.stderr.strip()[:500]}"
            )
        # `docker info --format` exits 0 even when the daemon is unreachable
        # (it prints the connection error to stderr and an empty template),
        # so a reachable daemon is one that reported its server version.
        if not result.stdout.strip():
            raise BackendUnavailableError(
                "docker daemon is not reachable (docker info reported no server "
                f"version): {result.stderr.strip()[:500]}"
            )

    @staticmethod
    def _writer_identity(profile: ContainmentProfile) -> Optional[Tuple[int, int]]:
        """The host identity a container must run as to write its host
        mounts; None when it writes none (or its identity is explicit)."""
        if profile.run_as_uid is not None:
            return None
        writable = []
        if profile.mount_workspace and profile.workspace_write:
            writable.append(os.path.abspath(profile.workspace_path))
        if profile.dependency_cache_writable:
            writable += [os.path.abspath(path) for path in profile.dependency_cache_paths]
        if profile.temp_path:
            writable.append(os.path.abspath(profile.temp_path))
        writable += [os.path.abspath(m.host_path) for m in profile.additional_mounts if m.writable]
        existing = [path for path in writable if os.path.exists(path)]
        if not existing:
            return None
        return resolve_host_writer_identity(existing, purpose="Contained execution writing a host mount")

    def prepare(self, profile: ContainmentProfile, command: List[str]) -> PreparedContainment:
        # R3: before any docker resource (network, proxy, container) exists, a writable dependency cache must be a verification scope's ephemeral one.
        _require_ephemeral_writable_caches(profile)
        docker_path = self._require_docker()

        if profile.network is NetworkAuthority.DEPENDENCY_REGISTRY_ONLY:
            if profile.image_reference is not None:
                raise ValueError("ContainmentProfile.image_reference is not supported for registry-scoped acquisition.")
            self._probe_daemon(docker_path)
            return self._prepare_registry_scoped(docker_path, profile, command)

        # UNRESTRICTED/DENIED - unchanged from the original SEC-001-P6 shape
        # for every field an existing (non-MCP) caller ever sets; the new
        # TOOL-003 P2 fields below are all additive and default to exactly
        # that original shape (see ContainmentProfile's own docstring).
        self._probe_daemon(docker_path)

        require_single_environment_source(profile)

        container_name = f"kriya-oci-{uuid.uuid4().hex[:12]}"
        resolved_toolchain = None
        if profile.image_reference is not None:
            # PRD-031A: a pinned tool image, run exactly as referenced.
            if profile.toolchain_identity is not None:
                raise ValueError("ContainmentProfile.image_reference and .toolchain_identity are mutually exclusive.")
            if not _PINNED_IMAGE_RE.fullmatch(profile.image_reference):
                raise BackendUnavailableError(
                    f"ContainmentProfile.image_reference {profile.image_reference!r} is not pinned "
                    "by digest (expected <repository>@sha256:<64 hex>); refusing a mutable reference."
                )
            image, cache_mount_point = profile.image_reference, None
        elif profile.toolchain_identity is not None:
            image = profile.toolchain_identity.containment_image
            cache_mount_point = _toolchain_cache_mount(profile.toolchain_identity)
            resolved_toolchain = _attest_toolchain_image(
                docker_path, image, profile.toolchain_identity, allow_pull=True,
            )
        else:
            image, cache_mount_point = _select_image_and_cache_mount(command)

        # LINUX-OCI-WORKSPACE-IDENTITY-001: with --cap-drop ALL, root inside
        # the container has no CAP_DAC_OVERRIDE, so on Linux it can neither
        # enter nor write a host-owned bind mount ("can't cd to
        # /kriya/workspace"; Docker Desktop's file sharing hides this on
        # macOS). A container that writes a host mount runs as the real
        # host identity owning it (SEC-008's rule, fail-closed on root or
        # an ownership mismatch) - never root, never widened capabilities,
        # never a host chmod/chown. An explicit run_as identity (TOOL-003
        # MCP profiles) is used as given.
        writer_identity = self._writer_identity(profile)
        run_as = (
            (profile.run_as_uid, profile.run_as_gid) if profile.run_as_uid is not None else writer_identity
        )
        # A non-root process owns its scratch tmpfs (also its working
        # directory when no workspace is mounted, OCI-NONROOT-TMPFS-WORKDIR-001).
        tmpfs_owner = f",uid={run_as[0]},gid={run_as[1]},mode=0700" if run_as is not None else ""
        args: List[str] = [
            docker_path, "run", "--rm", "--name", container_name,
            # PRD-031A: a pinned tool image must already be present; the
            # daemon never pulls it (no implicit network I/O on its behalf).
            *(["--pull", "never"] if profile.image_reference is not None else []),
            # Process/resource hardening - real cgroup/namespace controls,
            # not best-effort rlimits.
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", _PIDS_LIMIT,
            "--tmpfs", f"{_CONTAINER_TEMP}:rw,noexec,nosuid,size={_TMPFS_SIZE}{tmpfs_owner}",
        ]

        # TOOL-003 P2: `-i` (interactive, stdin kept open) for a persistent
        # bidirectional-stdio caller (an MCP server) - deliberately never
        # `-t` (a pseudo-TTY's line discipline/echo would corrupt MCP's
        # newline-delimited JSON-RPC framing). False (default) for every
        # existing finite/managed-service caller - identical to before.
        if profile.persistent_stdio:
            args.append("-i")

        # TOOL-003 P2: non-root execution (Task 7) - `--user uid:gid` only
        # when the caller explicitly resolved an identity (every existing
        # compile/test/managed-service caller leaves this None, unchanged:
        # root inside the container, exactly as before - revisiting THAT
        # is out of this pass's scope). Never `--privileged`, never a
        # Docker socket mount, never broader than `--cap-drop ALL` +
        # `no-new-privileges` above.
        if run_as is not None:
            args += ["--user", f"{run_as[0]}:{run_as[1]}"]

        # TOOL-003 P2: an opaque audit label (Task 12) - None (default) for
        # every existing caller, unchanged.
        if profile.authority_label is not None:
            args += ["--label", f"kriya.mcp-capability-digest={profile.authority_label}"]

        # Filesystem: ONLY these mounts ever exist - no host root, no
        # home directory, no Kriya source tree. Minimal and explicit by
        # construction (nothing else is ever added beyond what's built
        # here). TOOL-003 P2 (Task 3): `mount_workspace=False` means NO
        # workspace mount at all (an MCP profile granting neither
        # workspace_read nor workspace_write) - every existing caller
        # leaves this at its default True, unchanged. `workspace_write`
        # controls `ro` vs `rw` - every existing caller leaves this at its
        # default True (rw), unchanged.
        mounted_workspace: Optional[str] = None
        if profile.mount_workspace:
            workspace_host = os.path.abspath(profile.workspace_path)
            if not os.path.isdir(workspace_host):
                raise BackendUnavailableError(
                    f"ContainmentProfile.workspace_path {workspace_host!r} does not "
                    "exist or is not a directory - refusing to start a container "
                    "with no valid workspace mount."
                )
            ensure_authority_namespace(workspace_host, workspace_writable=profile.workspace_write)  # S1: created/validated on the host before anything starts
            args += bind_mount_args(workspace_host, _CONTAINER_WORKSPACE, writable=profile.workspace_write)
            args += ["-w", _CONTAINER_WORKSPACE]
            args += git_metadata_mount_args(profile, workspace_host)
            mounted_workspace = workspace_host
        else:
            args += ["-w", _CONTAINER_TEMP]

        # TOOL-003 P2 (Task 2/3): explicit extra host<->container binds -
        # kriya/mcp/capability.py's already-resolved, already-escape-
        # checked additional_read_paths/additional_write_paths, each one
        # MountSpec. Empty for every existing (non-MCP) caller, unchanged.
        for i, mount in enumerate(profile.additional_mounts):
            mount_host = os.path.abspath(mount.host_path)
            if not os.path.isdir(mount_host) and not os.path.isfile(mount_host):
                raise BackendUnavailableError(
                    f"ContainmentProfile.additional_mounts[{i}] {mount_host!r} does not exist."
                )
            args += bind_mount_args(mount_host, mount.container_path, writable=mount.writable)

        if profile.temp_path:
            temp_host = os.path.abspath(profile.temp_path)
            if not os.path.isdir(temp_host):
                raise BackendUnavailableError(
                    f"ContainmentProfile.temp_path {temp_host!r} does not exist "
                    "or is not a directory."
                )
            args += bind_mount_args(temp_host, f"{_CONTAINER_TEMP}/host", writable=True)

        for i, cache_path in enumerate(profile.dependency_cache_paths):
            cache_host = os.path.abspath(cache_path)
            if not os.path.isdir(cache_host):
                raise BackendUnavailableError(
                    f"ContainmentProfile.dependency_cache_paths[{i}] "
                    f"{cache_host!r} does not exist or is not a directory."
                )
            container_path = (
                cache_mount_point if i == 0 and cache_mount_point else f"{_CONTAINER_CACHE_PREFIX}/{i}"
            )
            args += bind_mount_args(cache_host, container_path, writable=profile.dependency_cache_writable)

        if profile.network is NetworkAuthority.DENIED:
            args += ["--network", "none"]
        # UNRESTRICTED: no --network flag -> docker's default bridge
        # network, full egress - never used for DEPENDENCY_REGISTRY_ONLY
        # (handled in its own branch above), so this never silently
        # under-restricts a profile that asked for something narrower.

        # ENVIRONMENT: explicit allowlist only, baked into argv as
        # `-e KEY=VALUE` (not inherited from the docker CLI's own host
        # environment, which stays untouched/full - the docker CLI is
        # trusted Kriya-invoked tooling, not the sandboxed payload; only
        # names EXPLICITLY on profile.env_allowlist ever reach the
        # container). `_HOST_ONLY_ENV_VARS` is excluded even when present
        # in the allowlist's resolved dict - found live, 2026-09-11: this
        # host's own `JAVA_HOME` (a macOS JDK path,
        # `sandbox_env_allowlist`'s own packaged default includes
        # "JAVA_HOME") was forwarded into a Maven container verbatim,
        # breaking Maven's own launcher script ("JAVA_HOME environment
        # variable is not defined correctly") since that path does not
        # exist inside the container at all. `sandbox_env_allowlist`'s
        # default list was written for host-mode execution, where
        # forwarding these is exactly right; every name in it is a real
        # host FILESYSTEM PATH with its own correct, image-provided
        # default already set inside any real toolchain container (HOME,
        # JAVA_HOME, etc.) - forwarding the host's own value can only ever
        # be wrong there, never merely redundant, so these never reach the
        # container regardless of what a caller's env_allowlist contains
        # (Invariant: host paths/interpreters must not leak accidentally
        # into container execution).
        #
        # TOOL-003 P2: resolved_env (default None) is an already-complete,
        # already-restricted environment (MCP's own SEC-003
        # build_mcp_subprocess_env() output) - baked into `-e` flags
        # VERBATIM, with `_HOST_ONLY_ENV_VARS` filtering deliberately
        # SKIPPED for this path. That filter exists to strip HOST
        # FILESYSTEM PATHS meaningless inside a generic toolchain
        # container (a macOS JAVA_HOME path, etc.) - a completely
        # different problem from SEC-003's own env composition, which
        # already excludes ambient HOME/proxy leakage by construction and
        # may deliberately INCLUDE an operator's explicit,
        # SEC-009-approved `mcp.<server>.env.HOME` override. Re-applying
        # this filter here would silently drop that explicit, approved
        # value - exactly the "explicit allowed env must appear" property
        # TOOL-003 P2 must preserve (Task 19), never a second, different,
        # container-specific env decision layered on top of SEC-003's own.
        if profile.resolved_env is not None:
            for key, value in profile.resolved_env.items():
                args += ["-e", f"{key}={value}"]
        else:
            container_env = {
                key: value for key, value in build_restricted_env(profile.env_allowlist).items()
                if key not in _HOST_ONLY_ENV_VARS
            }
            if writer_identity is not None:
                container_env.update(_non_root_home_env(container_env))
            container_env.update(_gradle_home_env(profile, cache_mount_point))
            container_env.update(_git_metadata_env(profile))
            for key, value in container_env.items():
                args += ["-e", f"{key}={value}"]

        # RESOURCES: --memory is a real, cgroup-enforced hard limit (accurate
        # mapping of profile.memory_mb). --cpus is a RATE cap (cores), not a
        # total CPU-TIME budget - there is no direct `docker run` flag for
        # "N seconds of CPU time total" the way RLIMIT_CPU gives
        # NullContainmentBackend, so profile.cpu_seconds is honored only as
        # a coarse concurrency cap here; the real backstop for "does not run
        # forever" is ProcessController's own wall-clock `timeout`, which
        # applies identically regardless of backend. Not claiming equivalence
        # with RLIMIT_CPU - see this module's docstring / LIMITATIONS.
        if profile.memory_mb is not None:
            mem = f"{profile.memory_mb}m"
            args += ["--memory", mem, "--memory-swap", mem]
        if profile.cpu_seconds is not None:
            args += ["--cpus", _CPU_RATE_CAP]

        # PRD-011: run exactly the content that was attested - its immutable
        # image ID, never the tag, which could be re-pointed in between.
        # S1: the anchor and the protected-leaf masks of the mounted workspace. Built last, right before the image, so no later refusal can leak
        # the scratch directories the masks use; they are removed by the same teardown that removes the container.
        mask_cleanup: Optional[Callable[[], None]] = None
        if mounted_workspace is not None:
            mask_args, mask_cleanup = authority_state_mask_args(mounted_workspace, workspace_writable=profile.workspace_write)
            args += mask_args
        args.append(resolved_toolchain.image_digest if resolved_toolchain is not None else image)

        def _cleanup() -> None:
            # Authoritative teardown - see PreparedContainment.cleanup's
            # own docstring for why --rm alone is not trusted here.
            try:
                subprocess.run(
                    [docker_path, "rm", "-f", container_name],
                    capture_output=True, timeout=15,
                )
            except Exception as e:
                logger.debug("docker rm -f %s failed (best-effort cleanup): %s", container_name, e)
            finally:
                if mask_cleanup is not None:
                    mask_cleanup()

        return PreparedContainment(
            env=None, preexec_fn=None, backend_name=self.name,
            command_prefix=args, cleanup=_cleanup,
            # W3-8: the owner-death watchdog removes this container if the owner is killed (``_cleanup`` above never runs then; the container is the Docker daemon's, not the CLI's)
            owner_death_cleanup=((docker_path, "rm", "-f", container_name),),
            # A pinned tool image (`image_reference`: Kriya's own static-analysis tool image) runs a fixed Kriya-chosen executable, not a project one, and its busybox shell would add PWD/SHLVL to the
            # environment; a persistent-stdio profile is an MCP server (its stdio is the protocol). Neither gets the stage. A managed service does (ProcessController.start_managed).
            finite_launch=_finite_launch_stage() if profile.image_reference is None and not profile.persistent_stdio else None,
            # SEC-001-P6 (managed-service containment): lets a caller
            # (service_runtime.py, for a long-lived container started via
            # start_managed()) run a FOLLOW-UP command inside this exact
            # container after it starts - e.g. a readiness/probe check
            # issued from the host but executed in the container's own
            # network namespace, with zero ports ever published.
            # `-i` (interactive/stdin-attached) is required for a caller's
            # own stdin_payload (a raw HTTP request, for the readiness/probe
            # scripts in service_runtime.py) to actually reach the
            # exec'd process - `docker exec` without `-i` leaves stdin
            # unattached, so a `cat >&3` inside the script would read EOF
            # immediately and the request would never be sent (confirmed
            # empirically: readiness/probe hung until ProcessController's
            # own timeout, not a docker-level failure).
            exec_target=[docker_path, "exec", "-i", container_name],
            toolchain_identity=resolved_toolchain,
        )

    def _prepare_registry_scoped(
        self, docker_path: str, profile: ContainmentProfile, command: List[str],
    ) -> PreparedContainment:
        """SEC-006: the real `NetworkAuthority.DEPENDENCY_REGISTRY_ONLY`
        implementation - see this module's own docstring for the full
        `authority -> proxy -> forced routing -> privilege drop` chain.
        Every check that CAN be done host-side, before any container that
        will run the untrusted command exists, is done here - a failure
        here is always `BackendUnavailableError` (fail closed, before
        spawn), never an in-container ambiguity."""
        hosts: Tuple[str, ...] = tuple(sorted(set(profile.network_destinations)))
        if not hosts:
            raise BackendUnavailableError(
                "NetworkAuthority.DEPENDENCY_REGISTRY_ONLY requires a non-empty "
                "network_destinations set - refusing to start an acquisition container with "
                "no authorized registry destinations at all (this would either be a silent "
                "full-deny that looks like a hang, or a configuration bug that must be fixed "
                "in AutonomyConfig.acquisition_registry_hosts, not worked around here)."
            )

        registry_mirror = profile.registry_mirror
        if registry_mirror is not None and _mirror_host(registry_mirror) not in hosts:
            raise BackendUnavailableError(
                f"ContainmentProfile.registry_mirror {registry_mirror!r}: its host is not in network_destinations {list(hosts)} - the mirror is reached through "
                "the same exact-host proxy ACL as every registry (AutonomyConfig.acquisition_registry_hosts); refusing, not widening."
            )

        workspace_host = os.path.abspath(profile.workspace_path)
        if not os.path.isdir(workspace_host):
            raise BackendUnavailableError(
                f"ContainmentProfile.workspace_path {workspace_host!r} does not exist or is "
                "not a directory - refusing to start a container with no valid workspace mount."
            )
        cache_hosts = [os.path.abspath(p) for p in profile.dependency_cache_paths]
        for cache_host in cache_hosts:
            if not os.path.isdir(cache_host):
                raise BackendUnavailableError(
                    f"ContainmentProfile.dependency_cache_paths entry {cache_host!r} does not "
                    "exist or is not a directory."
                )
        # SEC-008: resolved and validated BEFORE any docker resource
        # (network/proxy/image) is created - a bad identity fails fast,
        # never after already standing up infrastructure for a run that
        # cannot proceed.
        acquisition_uid, acquisition_gid = _resolve_acquisition_identity(workspace_host, cache_hosts)
        # S1: after the existing identity refusal (which keeps its precedence) and before any network or proxy exists, so a refusal leaks nothing.
        ensure_authority_namespace(workspace_host, workspace_writable=True)

        authority_id = compute_authority_id(hosts, registry_mirror)
        if profile.toolchain_identity is not None:
            image = profile.toolchain_identity.containment_image
            cache_mount_point = _toolchain_cache_mount(profile.toolchain_identity)
        else:
            image, cache_mount_point = _select_image_and_cache_mount(command)
        acq_image_tag = _acquisition_image_tag(image)
        _ensure_image(
            docker_path, acq_image_tag, _ACQUISITION_TOOLS_DOCKERFILE.format(base_image=image),
            purpose="acquisition firewall-tooling",
        )
        resolved_toolchain = (
            _attest_toolchain_image(
                docker_path, acq_image_tag, profile.toolchain_identity, allow_pull=False,
            )
            if profile.toolchain_identity is not None else None
        )
        _ensure_image(docker_path, _PROXY_IMAGE_TAG, _PROXY_DOCKERFILE, purpose="registry proxy")
        _check_net_admin_available(docker_path, acq_image_tag)

        run_id = uuid.uuid4().hex[:12]
        network_name = f"kriya-acq-net-{run_id}"
        proxy_name = f"kriya-acq-proxy-{run_id}"
        container_name = f"kriya-oci-{run_id}"

        logger.info(
            "Registry-scoped acquisition starting: authority_id=%s allowed_host_count=%d "
            "allowed_hosts=%s run_id=%s", authority_id, len(hosts), list(hosts), run_id,
        )

        net_create = subprocess.run(
            [docker_path, "network", "create", "--label", f"kriya.authority={authority_id}", network_name],
            capture_output=True, timeout=15, text=True,
        )
        if net_create.returncode != 0:
            raise BackendUnavailableError(
                f"Failed to create the per-run acquisition network {network_name!r}: "
                f"{net_create.stderr.strip()[:400]}"
            )

        def _remove_network() -> None:
            subprocess.run([docker_path, "network", "rm", network_name], capture_output=True, timeout=15)

        # CONTAINMENT-PROXY-START-TIMEOUT-ORPHAN-001: create, then one start; a client-side start timeout is indeterminate and is resolved by
        # observing this container under the launch's own deadline. On any failure the container goes first, the network second.
        squid_conf = _render_squid_conf(hosts)
        proxy_create_args = [
            "--label", f"kriya.authority={authority_id}",
            "--network", network_name, "--cap-drop", "ALL",
            *_mirror_host_gateway_args(registry_mirror),
            # Squid drops ITS OWN privileges internally (root ->
            # 'proxy' user, via setuid/setgid) at startup and
            # refuses to run as root - confirmed empirically:
            # --cap-drop ALL alone makes that internal drop fail
            # ("setgid: Operation not permitted") and squid
            # crash-loops (exit 139). SETUID/SETGID are the only
            # two capabilities added back - this container is
            # trusted Kriya-managed infrastructure (runs a fixed,
            # Kriya-authored config, never untrusted repo content),
            # not the payload NetworkAuthority constrains.
            "--cap-add", "SETUID", "--cap-add", "SETGID",
            "--security-opt", "no-new-privileges",
            "--entrypoint", "sh", _PROXY_IMAGE_TAG,
            "-c", f"printf '%s' {_shell_quote(squid_conf)} > /etc/squid/kriya.conf && "
                  f"exec squid -N -f /etc/squid/kriya.conf",
        ]
        try:
            setup_wait_seconds = _start_registry_proxy(docker_path, proxy_name, proxy_create_args, current_launch_deadline())
        except Exception as error:
            cleanup_failures = _remove_proxy_then_network(docker_path, proxy_name, network_name)
            refusal = (
                ProxyStartError(error.reason_code, error.detail, cleanup_failures) if isinstance(error, ProxyStartError)
                else ProxyStartError(PROXY_START_FAILED, f"Failed to start the registry proxy {proxy_name!r}: {error}", cleanup_failures)
            )
            if cleanup_failures:
                logger.warning("Registry proxy teardown after a failed start is INCOMPLETE (%s): %s", proxy_name, "; ".join(cleanup_failures))
            raise refusal from error

        def _remove_proxy_and_log_denied() -> None:
            try:
                logs = subprocess.run(
                    [docker_path, "exec", proxy_name, "cat", "/var/log/squid/access.log"],
                    capture_output=True, timeout=10, text=True,
                )
                denied = _extract_denied_hosts(logs.stdout or "")
                if denied:
                    logger.warning(
                        "Registry-scoped acquisition (authority_id=%s): proxy denied requests to "
                        "unauthorized host(s): %s - not auto-authorized; add to "
                        "autonomy.acquisition_registry_hosts if this is a legitimate registry "
                        "dependency.", authority_id, denied,
                    )
            except Exception as e:
                logger.debug("Could not read proxy logs for %s: %s", proxy_name, e)
            subprocess.run([docker_path, "rm", "-f", proxy_name], capture_output=True, timeout=15)

        try:
            # Host-side readiness probe (fail closed if the proxy never
            # comes up - never spawn the acquisition container against an
            # unready/misconfigured proxy).
            ready = False
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                probe = subprocess.run(
                    [docker_path, "exec", proxy_name, "nc", "-z", "-w1", "localhost", str(_PROXY_PORT)],
                    capture_output=True, timeout=5,
                )
                if probe.returncode == 0:
                    ready = True
                    break
                time.sleep(0.5)
            if not ready:
                raise BackendUnavailableError(
                    f"Registry proxy {proxy_name!r} did not become ready within 15s - refusing "
                    "to start acquisition (proxy readiness is a fail-closed precondition, never "
                    "an unrestricted-fallback trigger)."
                )
            proxy_ip = _container_ip(docker_path, proxy_name, network_name)
        except BackendUnavailableError:
            _remove_proxy_and_log_denied()
            _remove_network()
            raise
        except Exception as e:
            _remove_proxy_and_log_denied()
            _remove_network()
            raise BackendUnavailableError(f"Registry proxy readiness check failed: {e}") from e

        setup_script = _render_setup_script(proxy_ip, acquisition_uid, acquisition_gid, registry_mirror)

        args: List[str] = [
            docker_path, "run", "--rm", "--name", container_name,
            "--label", f"kriya.authority={authority_id}",
            "--network", network_name,
            # NET_ADMIN: the trusted setup script's own iptables/ip6tables
            # calls. SETUID/SETGID: that SAME script's privilege-drop
            # (`setpriv --reuid/--regid`) needs them to change UID/GID
            # away from root at all (confirmed empirically: without these,
            # setpriv itself fails with "setresuid failed: Operation not
            # permitted", before the untrusted command ever runs). Neither
            # capability survives the UID change into the untrusted
            # command's own process: Linux clears a process's effective/
            # permitted capability sets on a UID transition away from root
            # unless the caller explicitly asks to keep them (`setpriv
            # --keep-caps`, never used here) - verified live via
            # adversarial test M (untrusted process cannot regain
            # NET_ADMIN/root).
            "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
            "--cap-add", "SETUID", "--cap-add", "SETGID",
            "--security-opt", "no-new-privileges",
            "--sysctl", "net.ipv6.conf.all.disable_ipv6=1",
            "--sysctl", "net.ipv6.conf.default.disable_ipv6=1",
            "--pids-limit", _PIDS_LIMIT,
            "--tmpfs", f"{_CONTAINER_TEMP}:rw,size={_TMPFS_SIZE}",
            *bind_mount_args(workspace_host, _CONTAINER_WORKSPACE, writable=True),
            "-w", _CONTAINER_WORKSPACE,
            *git_metadata_mount_args(profile, workspace_host),
        ]

        for i, mount in enumerate(profile.additional_mounts):
            # OI-142 under containment (D2 S3): the validator's origin-tree project venv, writable for the pip install that populates it. Same shape
            # as the run path's loop - the acquisition container otherwise got only the workspace and the dependency caches, so an additional mount
            # a profile declared was silently absent from every registry-scoped command.
            mount_host = os.path.abspath(mount.host_path)
            if not os.path.isdir(mount_host) and not os.path.isfile(mount_host):
                _remove_proxy_and_log_denied()
                _remove_network()
                raise BackendUnavailableError(f"ContainmentProfile.additional_mounts[{i}] {mount_host!r} does not exist.")
            args += bind_mount_args(mount_host, mount.container_path, writable=mount.writable)

        for i, cache_path in enumerate(profile.dependency_cache_paths):
            cache_host = os.path.abspath(cache_path)
            if not os.path.isdir(cache_host):
                _remove_proxy_and_log_denied()
                _remove_network()
                raise BackendUnavailableError(
                    f"ContainmentProfile.dependency_cache_paths[{i}] {cache_host!r} does not "
                    "exist or is not a directory."
                )
            container_path = (
                cache_mount_point if i == 0 and cache_mount_point else f"{_CONTAINER_CACHE_PREFIX}/{i}"
            )
            args += bind_mount_args(cache_host, container_path, writable=profile.dependency_cache_writable)

        for key, value in build_restricted_env(profile.env_allowlist).items():
            if key in _HOST_ONLY_ENV_VARS:
                continue
            args += ["-e", f"{key}={value}"]
        for key, value in _gradle_home_env(profile, cache_mount_point).items():
            args += ["-e", f"{key}={value}"]
        for key, value in _git_metadata_env(profile).items():
            args += ["-e", f"{key}={value}"]

        if profile.memory_mb is not None:
            mem = f"{profile.memory_mb}m"
            args += ["--memory", mem, "--memory-swap", mem]
        if profile.cpu_seconds is not None:
            args += ["--cpus", _CPU_RATE_CAP]

        run_image = resolved_toolchain.image_digest if resolved_toolchain is not None else acq_image_tag
        # S1: the anchor and the protected-leaf masks of the writable workspace (verified above), built last so nothing after them can fail.
        mask_args, mask_cleanup = authority_state_mask_args(workspace_host, workspace_writable=True)
        args += mask_args
        args += ["--entrypoint", "/bin/sh", run_image, "-c", setup_script, "kriya-acq-cmd"]

        def _cleanup() -> None:
            try:
                subprocess.run([docker_path, "rm", "-f", container_name], capture_output=True, timeout=15)
            except Exception as e:
                logger.debug("docker rm -f %s failed (best-effort cleanup): %s", container_name, e)
            finally:
                if mask_cleanup is not None:
                    mask_cleanup()
            _remove_proxy_and_log_denied()
            _remove_network()

        return PreparedContainment(
            env=None, preexec_fn=None, backend_name=self.name,
            command_prefix=args, cleanup=_cleanup,
            owner_death_cleanup=((docker_path, "rm", "-f", container_name),),      # W3-8: see the single-network constructor above
            toolchain_identity=resolved_toolchain,
            finite_launch=_finite_launch_stage(),
            setup_wait_seconds=setup_wait_seconds,
        )


def _shell_quote(text: str) -> str:
    """POSIX single-quote a string for embedding into a `sh -c "..."`
    argument built in Python (the squid.conf content, written into the
    proxy container by its own startup `sh -c`) - handles literal single
    quotes in `text` (none exist in a generated squid.conf today, but this
    stays correct if that ever changes) without needing an external
    library."""
    return "'" + text.replace("'", "'\\''") + "'"

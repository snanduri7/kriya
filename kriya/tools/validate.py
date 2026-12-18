import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from kriya.capabilities import BUILD_ADAPTERS, GRADLE, JAVA, JAVAC, PIP, PYTHON, build_adapter_for_tool
from kriya.config.config import AutonomyConfig
from kriya.config.environment import KRIYA_DIRECTORY_NAME, PROJECT_PYTHON_INTERPRETER
from kriya.core.attempt_evidence import generated_sources
from kriya.core.attempt_evidence import scope as attempt_evidence_scope
from kriya.policy.enforcement import enforce_hard_invariants
from kriya.policy.errors import PolicyDeniedError
from kriya.policy.execution import ExecutionPolicy, extract_install_package_target
from kriya.policy.filesystem import is_within_scope, make_workspace_scope
from kriya.policy.model import ActionRequest, ActionType
from kriya.tools import test_execution
from kriya.tools.classpath_index import (
    MAVEN_DEPENDENCY_LIST_FILE,
    MAX_LISTING_BYTES,
    ClassIndex,
    build_class_index,
    build_descriptor_digests,
    describe_class_lookup,
)
from kriya.tools.containment import (
    BACKEND_BIND_SOURCE_MISSING_BUT_PRESENT_ON_HOST,
    BACKEND_TARGET_NOT_STARTED,
    DEPENDENCY_CACHE_SCOPE_REQUIRED,
    DEPENDENCY_SEED_INTEGRITY_FAILED,
    INFRASTRUCTURE_DIAGNOSTIC_CODES,
    PROJECT_VENV_NOT_DISCARDED,
    PROJECT_VENV_SOURCE_NOT_SCOPE_OWNED,
    ContainmentBackend,
    ContainmentProfile,
    ContainmentSetupError,
    DependencyCacheError,
    ExternalExecutionDecision,
    MountSpec,
    NetworkAuthority,
    TrustClass,
    backend_provides_isolation,
    decide_external_execution,
    infrastructure_diagnostic_line,
)
from kriya.tools.containment_oci import (
    MAVEN_CACHE_MOUNT,
    VENV_CONTAINER_PATH,
    compute_authority_id,
    finalize_registry_acquisition_result,
)
from kriya.tools.dependency_cache import (
    GREENFIELD_BUILD_DEFINITION_RECIPE,
    SEED_REPOSITORY,
    SEED_SCHEMA,
    SeedIntegrityError,
    create_ephemeral_cache,
    discard_project_venv,
    discard_staging,
    export_build_definition,
    is_ephemeral_cache,
    maven_build_definition,
    populate_from_seed,
    record_seed_attempt,
    remove_ephemeral_cache,
    seal_seed,
    sealed_seed,
    staging_directory,
    sweep_legacy_seeds,
)
from kriya.tools.dependency_execution import (
    ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES,
    MAVEN_INVOCATION_FAILED,
    PYTHON_ENVIRONMENT_UNAVAILABLE,
    MavenFormatterCorrection,
    OfflineFailureKind,
    classify_maven_offline_failure_text,
    classify_maven_validate_failure,
    log_acquisition_outcome,
    maven_absence_ancestry,
    maven_absence_verdict,
    maven_missing_artifact_signature,
    maven_model_text_assessment,
    maven_verification_argv,
    snapshot_maven_resolver_records,
)
from kriya.tools.dependency_execution import (
    MAVEN_ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES as MAVEN_ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES,  # re-exported: the gate orchestrator routes it
)
from kriya.tools.dependency_execution import (  # re-exported for the gate orchestrator's formatter staging (MAVEN-SPOTLESS-FORMATTER-CORRECTION-001)
    MAVEN_FORMATTER_APPLIED as MAVEN_FORMATTER_APPLIED,
)
from kriya.tools.dependency_execution import (
    MAVEN_FORMATTER_STAGING_REFUSED as MAVEN_FORMATTER_STAGING_REFUSED,
)
from kriya.tools.dependency_execution import (
    MAVEN_GATE_VERIFICATION_PROPERTIES as MAVEN_GATE_VERIFICATION_PROPERTIES,  # re-exported: the baseline identity binds them (MAVEN-GATE-FORMATTER-APPLY-MODE-001)
)
from kriya.tools.dependency_execution import (
    MAVEN_VALIDATE_NO_VERDICT_CODES as MAVEN_VALIDATE_NO_VERDICT_CODES,  # re-exported: the gate words these codes (kriya/workflow imports this module, not dependency_execution)
)
from kriya.tools.dependency_execution import (
    dependency_absence_message as dependency_absence_message,  # re-exported: the gate orchestrator and the Developer's check word the verdict
)
from kriya.tools.gate_view import (
    GATE_VIEW_PATH_CONFUSION,
    GATE_VIEW_UNAVAILABLE,
    GateView,
    GateViewError,
    build_gate_view,
    guard_against_origin,
    is_git_work_tree,
)
from kriya.tools.process import ProcessController
from kriya.tools.protected_artifacts import (
    PROTECTED_ARTIFACT_REQUIRES_ISOLATION,
    PROTECTED_ARTIFACT_TOOL_UNSUPPORTED,
    ProtectedArtifactError,
    binding_identity,
    load_protected_artifacts,
    protected_mounts,
    verify_gav_directories,
    verify_unchanged,
)
from kriya.tools.toolchain_identity import resolve_toolchain_selection

logger = logging.getLogger(__name__)


def get_pom_dependencies(pom_path: str) -> List[str]:
    """Parses a pom.xml's <dependency> entries into 'groupId:artifactId' strings.
    Module-level (not a PolymorphicValidator method) so callers that need this
    before/without constructing a validator - e.g. the Developer retry loop
    priming a "preserve these existing dependencies" prompt checklist before
    any generation happens, not just the reactive post-hoc regression check
    below - can reuse the exact same parsing logic."""
    if not os.path.exists(pom_path):
        return []
    try:
        tree = ET.parse(pom_path)
        root = tree.getroot()
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"
        deps = []
        for dep in root.findall(f".//{ns}dependency"):
            groupId_elem = dep.find(f"{ns}groupId")
            artifactId_elem = dep.find(f"{ns}artifactId")
            if groupId_elem is not None and artifactId_elem is not None:
                deps.append(f"{groupId_elem.text.strip()}:{artifactId_elem.text.strip()}")
        return deps
    except Exception as e:
        logger.warning(f"Failed to parse POM dependencies at {pom_path}: {e}")
        return []


def get_pom_reactor_modules(pom_path: str) -> List[str]:
    """Parses a pom.xml's <modules><module>...</module></modules> entries -
    the declared child modules of a Maven reactor aggregator. Module-level
    (not a PolymorphicValidator method), same style/namespace-handling as
    get_pom_dependencies() above, so a caller needing this before/without a
    validator instance can reuse it identically.

    A genuine multi-module reactor's ROOT pom.xml (packaging=pom) has no
    compiled output of its own - each declared module compiles into its
    OWN <module>/target/classes, not <workspace_root>/target/classes (P7
    production-validation, 2026-09-07: confirmed live - Maven correctly
    reported BUILD SUCCESS for a real 3-module reactor while the compile-
    check gate's own workspace-root-only target/classes check rejected
    every single attempt, 16 times, regardless of code correctness, because
    it was written assuming a single-module layout). Degrades to an empty
    list (never raises) on any parse failure or a genuinely single-module
    project with no <modules> block at all - callers must treat an empty
    result as "not a reactor," not as "reactor with zero modules."""
    if not os.path.exists(pom_path):
        return []
    try:
        tree = ET.parse(pom_path)
        root = tree.getroot()
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"
        modules_elem = root.find(f"{ns}modules")
        if modules_elem is None:
            return []
        return [
            m.text.strip() for m in modules_elem.findall(f"{ns}module")
            if m.text and m.text.strip()
        ]
    except Exception as e:
        logger.warning(f"Failed to parse POM reactor modules at {pom_path}: {e}")
        return []


# MAVEN-COMPILE-GATE-SCOPE-001. A reactor module directory as the root pom.xml declares it, in the only form this gate hands to `mvn -pl`: a plain relative
# path. Anything else (Maven's own selector syntax: `!`, `+`, `?`, `:artifactId`, a comma, whitespace, a parent reference) is never passed through.
_PLAIN_REACTOR_MODULE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")


def maven_compile_selection(workspace_root: str, files: Sequence[str]) -> Tuple[Tuple[str, ...], Optional[str]]:
    """MAVEN-COMPILE-GATE-SCOPE-001 (owner GO 2026-11-21). Which declared reactor modules OWN ``files`` (the compile gate's change set), so the gate can
    build those modules and what they depend on (`-pl <modules> -am`) instead of every module of the reactor. MEASURED (Brownfield B1 run
    20261121T063131-85d8552d, attempt 10): a whole-reactor `mvn clean compile` built the candidate's own module and 17 others, then failed in an untouched
    module that cannot build below the `package` phase (maven-dependency-plugin unpack-dependencies, MDEP-98), and the gate had no verdict to give.

    Returns ``(modules, None)`` when EVERY file is owned by exactly one declared module: its nearest enclosing directory holding a pom.xml is a module the
    root pom.xml declares. Returns ``((), None)`` for a workspace that is not a reactor (nothing changes for it). Returns ``((), reason)`` for a reactor whose
    ownership is not proven for every file - a build file changed, a file of the root project, a nested or undeclared module, a module entry that is not a
    plain relative path: the caller then keeps the whole-reactor build, the contract this gate had before, and says so. Ownership is never guessed and a
    module name is never taken from anything but the root pom.xml's own <modules>."""
    reactor = get_pom_reactor_modules(os.path.join(workspace_root, "pom.xml"))
    if not reactor:
        return (), None
    declared = set()
    for entry in reactor:
        module = entry.strip().rstrip("/")
        if not _PLAIN_REACTOR_MODULE_RE.fullmatch(module) or ".." in module.split("/"):
            return (), f"the reactor declares a module that is not a plain relative path ({entry!r})"
        declared.add(module)
    owners = set()
    for raw in files:
        path = str(raw).replace(os.sep, "/")
        parts = path.split("/")
        if not path or path.startswith("/") or ".." in parts or "" in parts or "." in parts:
            return (), f"a changed path is not a plain workspace-relative path ({raw!r})"
        if parts[-1] == "pom.xml":
            return (), f"a build file changed ({path}): any module may be affected"
        owner = None
        for depth in range(len(parts) - 1, 0, -1):
            directory = "/".join(parts[:depth])
            if os.path.isfile(os.path.join(workspace_root, directory, "pom.xml")):
                owner = directory
                break
        if owner is None:
            return (), f"{path} belongs to the reactor's root project, not to one declared module"
        if owner not in declared:
            return (), f"{path} belongs to {owner}, which the root pom.xml does not declare as a module (a nested or undeclared module)"
        owners.add(owner)
    if not owners:
        return (), "the change set names no file"
    return tuple(sorted(owners)), None


def get_pom_own_coordinate(pom_path: str) -> Optional[str]:
    """Reads a pom.xml's own top-level <groupId>/<artifactId> (direct children of
    <project>, not nested inside any <dependency>) as a single 'groupId:artifactId'
    string. Confirmed live as a real, previously-unnoticed gap: Maven's own build
    banner (`[INFO] ----------------< groupId:artifactId >-----------------`,
    printed at the start of every build) matches the exact same coordinate shape
    extract_error_search_terms() looks for - without this, a project's own
    made-up artifact ID gets treated as a genuine third-party library worth an
    outbound search, wasting a real repeated-failure live-lookup recovery
    attempt on a term that can never find anything useful."""
    if not os.path.exists(pom_path):
        return None
    try:
        tree = ET.parse(pom_path)
        root = tree.getroot()
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"
        group_elem = root.find(f"{ns}groupId")
        artifact_elem = root.find(f"{ns}artifactId")
        if group_elem is not None and artifact_elem is not None and group_elem.text and artifact_elem.text:
            return f"{group_elem.text.strip()}:{artifact_elem.text.strip()}"
        return None
    except Exception as e:
        logger.warning(f"Failed to parse POM's own coordinate at {pom_path}: {e}")
        return None


def _has_real_requirements(requirements_path: str) -> bool:
    """A requirements.txt with no real entries (empty, or comments only) isn't
    worth the cost of creating a venv and running pip over - module-level since
    it's a pure text check, no PolymorphicValidator state needed."""
    try:
        with open(requirements_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    return True
    except Exception:
        pass
    return False


_VENV_INSTALLED_MARKER = ".kriya-installed.json"


def _installed_specifiers(venv_dir: str) -> Optional[List[str]]:
    """The pip specifiers Kriya last installed into ``venv_dir`` (the marker
    written after a successful install), None when the venv has no marker
    (never created by this mechanism, or its install never completed)."""
    try:
        with open(os.path.join(venv_dir, _VENV_INSTALLED_MARKER), "r", encoding="utf-8") as handle:
            recorded = json.load(handle)
    except (OSError, ValueError):
        return None
    specifiers = recorded.get("specifiers") if isinstance(recorded, dict) else None
    return [s for s in specifiers if isinstance(s, str)] if isinstance(specifiers, list) else None


def python_dependency_declaration(workspace_path: str) -> Tuple[bool, bool]:
    """``(requirements_txt, pyproject)``: whether the workspace declares real third-party dependencies in a ``requirements.txt`` (entries beyond comments) and/or a PEP 621 ``pyproject.toml``
    ``[project] dependencies`` array - the same two declarations ``_resolve_python_interpreter`` installs into the project environment. Pure read; used to decide whether a verified run command
    needs an install step before it is a normal user invocation (kriya/workflow/run_recipe.py)."""
    requirements = os.path.join(workspace_path, "requirements.txt")
    pyproject = os.path.join(workspace_path, "pyproject.toml")
    return (os.path.exists(requirements) and _has_real_requirements(requirements),
            os.path.exists(pyproject) and bool(_pyproject_dependencies(pyproject)))


def _declared_specifiers(workspace_path: str, install_args: Sequence[str]) -> List[str]:
    """The dependency specifiers ``install_args`` declares: the flat list
    itself, or - for ``-r <file>`` - the requirement lines of that file as
    they are NOW (comments, blanks and pip options dropped), read on the host
    whether the argument is absolute or workspace-relative. A removed line is
    then a removed specifier, like a removed pyproject entry."""
    if not (len(install_args) == 2 and install_args[0] == "-r"):
        return [str(arg) for arg in install_args]
    path = install_args[1]
    full = path if os.path.isabs(path) else os.path.join(workspace_path, path)
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return [f"-r:{path}:unreadable"]
    return sorted({line.split("#", 1)[0].strip() for line in lines
                   if line.split("#", 1)[0].strip() and not line.lstrip().startswith("-")})


def _record_installed_specifiers(venv_dir: str, specifiers: Sequence[str]) -> None:
    """Record the specifiers just installed beside the venv (``_installed_specifiers`` reads it back)."""
    try:
        with open(os.path.join(venv_dir, _VENV_INSTALLED_MARKER), "w", encoding="utf-8") as handle:
            json.dump({"specifiers": sorted(set(specifiers))}, handle)
    except OSError as error:  # without the marker the venv's set is unknown: the next attempt rebuilds it (fail closed)
        logger.warning(f"Project venv marker not written ({error}); the venv will be rebuilt on the next attempt")


def _pyproject_dependencies(pyproject_path: str) -> List[str]:
    """Extracts PEP 621's [project.dependencies] array - plain requirement
    strings, the same shape a requirements.txt line already is - so a
    Python goal using "Python packaging conventions" (pyproject.toml, no
    requirements.txt) gets the same isolated, dependency-installed
    interpreter _resolve_python_interpreter() already gives a requirements.
    txt project. PRV-17 (2026-09-03) root cause: this project-marker was
    already recognized for STACK DETECTION (_detect_stack below already
    treats pyproject.toml as a Python marker) but never consulted for
    DEPENDENCY INSTALLATION - a goal declaring Django only in pyproject.toml
    got a bare interpreter with nothing installed, so `python -m pytest`
    failed with `ModuleNotFoundError: No module named 'django'` on every
    attempt regardless of how many times the Developer regenerated source.

    Degrades to an empty list (never raises) on any parse failure or a
    missing/malformed [project.dependencies] - matching _has_real_
    requirements' own "not worth the cost" posture and _ensure_project_venv's
    "infrastructure problem, not a code retry's job" posture for venv
    resolution: a caller that gets [] here falls through to sys.executable
    exactly as it did before this function existed, never a hard failure.
    Parsed with kriya/core/tomlcompat.py, so a 3.10 interpreter reads the
    same dependencies as 3.11+."""
    from kriya.core.tomlcompat import tomllib

    try:
        with open(pyproject_path, "rb") as fh:
            data = tomllib.load(fh)
    except Exception:
        return []
    dependencies = data.get("project", {}).get("dependencies")
    if not isinstance(dependencies, list):
        return []
    return [dep for dep in dependencies if isinstance(dep, str) and dep.strip()]


def _reactor_coordinates(root: str) -> Set[str]:
    """``groupId:artifactId`` of every POM in the project tree (a module's groupId may be inherited from its ``<parent>``)."""
    found: Set[str] = set()
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (KRIYA_DIRECTORY_NAME, ".git", "target", "node_modules")]
        if "pom.xml" not in files:
            continue
        try:
            project = ET.parse(os.path.join(directory, "pom.xml")).getroot()
        except (ET.ParseError, OSError):
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: child for child in project}
        parent = {child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in fields["parent"]} if "parent" in fields else {}
        group = (fields["groupId"].text or "").strip() if "groupId" in fields else parent.get("groupId", "")
        artifact = (fields["artifactId"].text or "").strip() if "artifactId" in fields else ""
        if group and artifact:
            found.add(f"{group}:{artifact}")
    return found


def _log_acquisition_errors(goal_desc: str, result: Mapping[str, Any]) -> None:
    """ADAPTIVE-DEPENDENCY-CLOSURE-001 (MEASURED, run 301fb574: the run log said only "exited 1"): a failed acquisition's own Maven ``[ERROR]`` lines go to the
    run log, so a stop names what the registry actually answered. Evidence only."""
    if result.get("returncode") in (0, None):
        return
    lines = [line for line in (str(result.get("stdout") or "") + "\n" + str(result.get("stderr") or "")).splitlines() if line.startswith("[ERROR]")]
    if lines:
        logger.warning("Acquisition (maven, goal=%r) Maven errors:\n%s", goal_desc, "\n".join(lines[:12])[:3000])


def acquisition_evidence(argv: Sequence[str], result: Optional[Mapping[str, Any]], *,
                         reason: Optional[str] = None) -> Dict[str, Any]:
    """GRADLE-ACQUISITION-EVIDENCE-001 (BACKEND-READINESS-004): a bounded record
    of a dependency-acquisition phase - what ran, its exit/timeout, output
    tails and the egress record it ran under. Preparation evidence only: it
    is attached to the offline result under its own key (``acquisition_
    evidence``) and never merged into the verdict's output, so a
    ``*_ACQUISITION_INCOMPLETE`` stop can say WHICH artifact and host failed."""
    if result is None:
        return {"argv": list(argv), "invoked": False, "reason": reason}
    return {"argv": list(argv), "invoked": True, "returncode": result.get("returncode"),
            "timeout": bool(result.get("timeout")), "stdout_tail": str(result.get("stdout") or "")[-4000:],
            "stderr_tail": str(result.get("stderr") or "")[-4000:], "egress": result.get("egress"),
            "toolchain_identity": result.get("toolchain_identity")}


def with_acquisition_evidence(result: Dict[str, Any], evidence: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if evidence is None:
        return result
    marked = dict(result)
    marked["acquisition_evidence"] = evidence
    return marked


_EXECUTION_EVIDENCE_KEYS = (
    # PRD-011: the attested contained toolchain (image, content digest,
    # declared and observed runtime/build-tool versions).
    "toolchain_identity",
    # PRD-012: the outbound-network authority the process ran under
    # (capability class, destinations, authority source, backend).
    "egress",
    # LINUX-JVM-RLIMIT-AS-001: how the CPU/memory budget was enforced
    # (strategy, budget, address-space limit, JVM options).
    "resources",
    # D6: untracked files the application created while it ran (paths only),
    # recorded and discarded - never candidate bytes.
    "runtime_artifacts",
    # DEMO-RESET-REUSES-DOCKER-BIND-ANCESTOR-PATH-001: a container backend's `bind source path does not exist` start refusal with the host facts captured when it returned (observation only).
    "infrastructure_diagnostic",
    # BIND-SOURCE-RELAUNCH-001: the one bounded relaunch after that refusal while the source existed on the host - the first launch's diagnostic and the relaunch's outcome.
    "infrastructure_recovery",
)


# A gate result that passed WITHOUT verifying anything carries one of these (lower-case) phrases in its output; every consumer of gate
# evidence (workflow._gate_outcome_proven, verified_no_change) treats such a pass as unconfirmed, never as proof.
UNCONFIRMED_GATE_MARKERS = (
    "quality gate skipped", "not confirmed", "no compile check available",
    "no test runner available", "no java test config found",
)
NO_FILES_TO_COMPILE = "No files to compile check: quality gate skipped, NOT confirmed to compile (no compiler ran)."


def gate_output_unconfirmed(output: Any) -> bool:
    return any(marker in str(output or "").lower() for marker in UNCONFIRMED_GATE_MARKERS)


def execution_evidence(result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The containment evidence a validator/process result carries, as the
    gate-outcome fields that persist it with the verdict. Empty for an
    uncontained result - host mode never claims an identity or a network
    decision it did not make."""
    if not isinstance(result, dict):
        return {}
    return {key: result[key] for key in _EXECUTION_EVIDENCE_KEYS if result.get(key) is not None}



_GATE_WALK_SKIP = frozenset({".git", ".kriya", "node_modules", "target", "build", ".gradle", "__pycache__"})


def _project_dirs(cwd: str, holds: Callable[[List[str]], bool]) -> List[str]:
    """Directories under ``cwd`` (inclusive) whose files satisfy ``holds``."""
    found = []
    for directory, subdirs, files in os.walk(cwd):
        subdirs[:] = [d for d in subdirs if d not in _GATE_WALK_SKIP and not d.startswith(".")]
        if holds(files):
            found.append(directory)
    return found


_GRADLE_BUILD_SCRIPTS = ("build.gradle", "build.gradle.kts")


def gradle_project_dirs(cwd: str) -> List[str]:
    """Every Gradle project directory under ``cwd`` (inclusive): one holding
    ``build.gradle[.kts]``, or ``<directory name>.gradle[.kts]`` - the
    widely used settings convention (``ProjectDescriptor.setBuildFileName``,
    ``childProject.buildFileName = "${childProject.name}.gradle"``; Gradle's
    own build uses it). A name predicate, not a parse of settings.gradle:
    it recognises that convention only. GRADLE-SUBPROJECT-BUILD-FILE-001
    (BACKEND-FINAL-CLOSURE-005, MEASURED on JavaHamcrest: ``hamcrest/
    hamcrest.gradle``): a subproject the old predicate missed had its
    ``build/test-results`` never cleared nor read, so the suite's structured
    evidence was STRUCTURED_REPORT_MISSING and a correct candidate's
    suite-preservation requirement could never close (a false negative)."""
    found = []
    for directory, subdirs, files in os.walk(cwd):
        subdirs[:] = [d for d in subdirs if d not in _GATE_WALK_SKIP and not d.startswith(".")]
        name = os.path.basename(directory)
        if any(script in files for script in _GRADLE_BUILD_SCRIPTS) or f"{name}.gradle" in files or f"{name}.gradle.kts" in files:
            found.append(directory)
    return found


def gate_output_roots(cmd: List[str], cwd: str) -> List[str]:
    """FILE-INTEGRITY-CONTRACT-001B: where the toolchain ``cmd`` invokes
    writes its own build output, by that tool's documented default layout -
    the only new files a verification gate running ``cmd`` may create:
    Maven: ``target/`` of every module (a directory holding ``pom.xml``);
    Gradle: ``build/`` of every project (``build.gradle[.kts]`` or the
    ``<directory>.gradle[.kts]`` convention) plus the root ``.gradle/`` cache; ``javac -d X``: exactly ``X``; Python (any
    interpreter, ``py_compile`` or pytest run): ``__pycache__/`` of every
    directory holding ``.py`` sources (PEP 3147) plus pytest's
    ``.pytest_cache/``. Anything else is repository content."""
    if not cmd:
        return []
    tool = os.path.basename(cmd[0])
    adapter = build_adapter_for_tool(tool)
    if adapter is not None:
        return adapter.output_roots(cmd, cwd)
    return []


# Attempts to create the project venv from nothing before the gate reports PYTHON_ENVIRONMENT_UNAVAILABLE (WAVE8-PY-RUNTIME-ONLY-VENV-BOOTSTRAP-001).
VENV_CREATION_ATTEMPTS = 2
RUNTIME_VERIFICATION_GATE = "runtime_verification"
# FS-1C2 B2-a: the operator acceptance file (PolymorphicValidator.run_acceptance).
ACCEPTANCE_GATE = "acceptance"


def _record_gate_result(name: str, result: Any, started: float, *, error: Optional[BaseException] = None) -> None:
    """LR-R1-M1 ``gate.result`` for one validator gate invocation, passing or
    failing, recorded after the gate (and its tree check) - observational."""
    if attempt_evidence_scope.capture_mode() is None:
        return
    try:
        output = result.get("output") if isinstance(result, dict) else None
        text, meta = attempt_evidence_scope.bounded_output(output)
        payload = {
            "stage": "validator", "gate": name, "duration_seconds": round(time.monotonic() - started, 3),
            "success": result.get("success") if isinstance(result, dict) else None,
            "exit_code": result.get("exit_code", result.get("returncode")) if isinstance(result, dict) else None,
            "timed_out": result.get("timed_out") if isinstance(result, dict) else None,
            **({"purpose": attempt_evidence_scope.current_gate_purpose()} if attempt_evidence_scope.current_gate_purpose() else {}),   # WHY this gate ran, declared by its orchestrator (absent = not recorded)
            "runtime_artifacts": result.get("runtime_artifacts") if isinstance(result, dict) else None,
            **({"infrastructure_recovery": result["infrastructure_recovery"]} if isinstance(result, dict) and result.get("infrastructure_recovery") else {}),   # BIND-SOURCE-RELAUNCH-001: both launches stay in evidence
            "error_type": type(error).__name__ if error is not None else None,
            **meta,
        }
        content = {"output": text}
        report = test_execution.report_from_result(result)
        if report is not None:
            # FS-1A: which test identities this invocation executed (summary in
            # the payload, the full per-identity report as content).
            payload["test_execution"] = report.summary()
            content["test_execution"] = json.dumps(report.to_dict(), sort_keys=True)
        pytest_evidence = result.get("pytest_evidence") if isinstance(result, dict) else None
        if isinstance(pytest_evidence, dict):
            # REG-R1: the raw streams and the JUnit report behind a pytest
            # verdict, each bounded like the output (content-addressed blobs).
            integrity = (pytest_evidence.get("evidence") or {}).get("integrity") or {}
            payload["pytest_evidence"] = {"complete": pytest_evidence.get("complete"),
                                          "integrity_ok": integrity.get("ok"),
                                          "integrity_reason": integrity.get("reason")}
            for name, raw in (pytest_evidence.get("raw") or {}).items():
                raw_text, raw_meta = attempt_evidence_scope.bounded_output(raw)
                if raw_text is not None:
                    content[f"pytest_{name}"] = raw_text
                    payload[f"pytest_{name}"] = raw_meta
    except Exception as record_error:  # observational: never alters the gate
        logger.warning("Attempt evidence: gate.result not built (%s)", record_error)
        return
    attempt_evidence_scope.emit("gate.result", payload, content=content)


def _verification_gate(name: str):
    """A validator method that runs repository/toolchain code is a named
    verification gate. FILE-INTEGRITY-CONTRACT-001: when a tree is bound
    (``self.tree_binding``, file_integrity.VerificationTreeBinding), the gate
    is preceded by a check (a change between verification steps is caught
    before this gate runs on it) and followed - after the whole method,
    outside every handler inside it, so no internal ``except`` can turn it
    into an ordinary result - by the check
    that repository content and candidate are exactly what was bound; a
    change raises the typed VerificationTreeMutated stop. It is checked on
    the exception path too, so an error never hides a mutation.

    OI-142: the OUTERMOST gate (or ``verification_session``) of a validator runs in a fresh view of the bound tree (kriya/tools/
    gate_view.py), not in the shared worktree; a gate nested in it shares that view. The tree binding is checked before the view is
    built (the worktree still is the bound tree), against the view after the gate (the bound content is what the verdict is about,
    and nothing unauthorized was created), and against the worktree after the gate (nothing reached it by an absolute path)."""
    # D6: only the gate that runs the candidate APPLICATION may leave untracked
    # runtime state; it is recorded and discarded (VerificationTreeBinding.check).
    ephemeral = name == RUNTIME_VERIFICATION_GATE

    def decorate(method):
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            with self.dependency_cache_scope():  # R3: the outermost gate's ephemeral dependency layer; removed after the view is closed
                scope = self._enter_gate_scope(name)
                previous, self._gate = self._gate, name
                started = time.monotonic()
                try:
                    try:
                        result = method(self, *args, **kwargs)
                    except BaseException as error:
                        _record_gate_result(name, None, started, error=error)
                        self._leave_gate_scope(name, ephemeral)
                        raise
                    finally:
                        self._gate = previous
                    artifacts = self._leave_gate_scope(name, ephemeral)
                    if ephemeral and artifacts is not None and isinstance(result, dict):
                        result["runtime_artifacts"] = artifacts
                    if self._bind_source_recovery is not None and isinstance(result, dict):
                        result.setdefault("infrastructure_recovery", self._bind_source_recovery)   # BIND-SOURCE-RELAUNCH-001: whatever shape the gate's own result has
                    _record_gate_result(name, result, started)
                    return result
                finally:
                    self._close_gate_scope(scope, name)
        return wrapper
    return decorate


# --- EFFECTIVE ARGV (owner ruling 2026-11-07, RUNTIME-APPROVED-ARGV-VS-EXECUTED-INTERPRETER-001) --------------------------------------------------------------------------------------------
PYTHON_LAUNCHERS = ("python", "python3")


def detect_workspace_stack(workspace_path: str) -> str:
    """``java`` | ``ruby`` | ``python`` | ``unknown`` for the workspace at ``workspace_path``: the validator's own stack detection (``PolymorphicValidator._detect_stack`` delegates here), pure so a
    caller with no validator - the approval subject derivation - asks the same question and gets the same answer. Explicit project markers beat loose sources; it reads the directory and writes nothing."""
    if (any(adapter.detects(workspace_path) for adapter in BUILD_ADAPTERS if adapter.language == "java")
            or os.path.exists(os.path.join(workspace_path, "src", "main", "java"))):
        return "java"
    if (os.path.exists(os.path.join(workspace_path, "Gemfile")) or os.path.exists(os.path.join(workspace_path, "Rakefile"))
            or os.path.exists(os.path.join(workspace_path, "spec"))):
        return "ruby"
    if any(adapter.detects(workspace_path) for adapter in BUILD_ADAPTERS if adapter.language == "python"):
        return "python"
    if JAVA.has_sources(workspace_path):
        return "java"
    if PYTHON.has_sources(workspace_path):
        return "python"
    return "unknown"


def effective_command(command: List[str], workspace_path: str) -> List[str]:
    """The EFFECTIVE argv of ``command`` in ``workspace_path``: in a Python workspace a bare ``python``/``python3`` (or Kriya's own ``sys.executable``, which a bare ``python`` becomes when none is
    on PATH) IS the project interpreter, so its effective argv names ``PROJECT_PYTHON_INTERPRETER``. Pure and side-effect free (it neither creates the environment nor checks that it exists): what a
    human approves, what is fingerprinted and what executes are this same argv, so nothing about the interpreter is decided after the approval. Every other command, and every command of a
    non-Python workspace, is returned unchanged."""
    if command and (command[0] in PYTHON_LAUNCHERS or command[0] == sys.executable) and detect_workspace_stack(workspace_path) == "python":
        return [PROJECT_PYTHON_INTERPRETER, *command[1:]]
    return list(command)


class PolymorphicValidator:
    """Detects workspace language stack and executes syntactic compile checks and dynamic test runners."""

    # OI-142: class-level defaults so an instance built without __init__ (a test double, a probe of one method) has no view, never an AttributeError.
    _gate_view: Optional[GateView] = None
    _gate_view_binding: Any = None
    last_gate_view_changes: Tuple[str, ...] = ()
    # R3: the ephemeral dependency layers of the outermost verification scope now open (None: no scope is open, so no cache may be asked for).
    _cache_scope_depth: int = 0
    _gate_caches: Optional[Dict[str, str]] = None
    # BIND-SOURCE-RELAUNCH-001: the record of the ONE relaunch the outermost verification scope now open has used (None: none used). Reset when that scope opens.
    _bind_source_recovery: Optional[Dict[str, Any]] = None
    # PYTHON-VENV-SOURCE-REUSE-001: the project venv of a view-backed scope is bind-mounted from a HOST source the scope owns - an ephemeral unit (kriya/tools/dependency_cache.py), never
    # a pathname that is removed and recreated. ``_venv_source`` is the one source of truth for what is bound (None: the scope has no venv yet); ``_venv_units`` are every unit the
    # scope allocated (the retry's and a rebuild's earlier ones included), all kept until the outermost scope ends so no allocated pathname can be handed out again within it.
    _venv_source: Optional[str] = None
    _venv_units: Tuple[str, ...] = ()

    def __init__(
        self,
        workspace_path: str,
        original_workspace_path: Optional[str] = None,
        autonomy_cfg: Optional[AutonomyConfig] = None,
        java_home_override: Optional[str] = None,
        authorized_dependency_removals: Optional[Iterable[str]] = None,
        toolchain_declaration_mutable: bool = False,
        dependency_lookup_allowed: bool = False,
    ) -> None:
        # B2: the egress authority's decision (kriya.workflow.egress_authority.dependency_lookup_decision), handed in by the
        # caller that holds the full configuration; a validator built without it never contacts the public registry.
        self.dependency_lookup_allowed = bool(dependency_lookup_allowed)
        self.workspace_path = os.path.abspath(workspace_path)
        self.original_workspace_path = os.path.abspath(original_workspace_path) if original_workspace_path else None
        # D2 S3: the trees THIS validator's executions may prepare a Git-metadata mount target in (realpaths): a gate view, a Kriya-created
        # tooling directory, and an execution copy - a disposable copy its CREATOR made WITHOUT ``.git`` and removes itself (the Java acceptance
        # export, the authority-bundle scratch, the named-test base export). A canonical, original, candidate or authority-bearing tree is never
        # in this set. An execution copy enters it only through ``declare_execution_copy``, called by the component that created the copy (never
        # by a downstream factory, never inferred from a path): its non-Git classification is decided there, once - containment's own ``.git``
        # mount target must never turn it into a Git work tree for a later gate (``_open_gate_view``).
        self._owned_trees: Set[str] = set()
        self._pinned_non_git = False
        self.autonomy_cfg = autonomy_cfg or AutonomyConfig()
        self.stack = self._detect_stack()
        self.toolchain_identity = None
        self._protected_in_use: Tuple[Any, ...] = ()   # MR-2: the protected artifacts the profile just built mounts (verified again after the command)
        self._protected_cache_host: Optional[str] = None   # MAVEN-PACKAGE-PROTECTED-GAV-001: the scope repository holding their GAV directories
        # SO-1R (MAVEN-DEPENDENCY-SEED-002): whether this validator's Maven heads start from the committed base's sealed seed (False only for the
        # seeder itself), the canonical workspace whose committed base the seed is derived from when the component that made a git-less execution
        # copy declares it (the authority run, the candidate promotion), and what the last head was populated with (evidence).
        self.dependency_seed_allowed = True
        self.seed_origin_workspace: Optional[str] = None
        self.dependency_seed_in_use: Optional[Dict[str, Any]] = None
        # FILE-INTEGRITY-CONTRACT-001: when a verification sequence binds its
        # tree (file_integrity.VerificationTreeBinding), every gate method
        # (_verification_gate) is followed by a check that the repository
        # content and candidate are exactly what was bound.
        self.tree_binding: Any = None
        # MAVEN-SPOTLESS-CHECK-ATTRIBUTION-001: the current work unit's authorized-writer set (GenerationState.all_files_written), handed over by the candidate
        # gate together with the bound tree. None on every other validator (baseline, replay, acceptance, recovery): nothing is attributed to a candidate there.
        self.candidate_write_paths: Optional[frozenset] = None
        # MAVEN-SPOTLESS-FORMATTER-CORRECTION-001: whether the compile gate may run the project's formatter on an owned Spotless rejection (set only by the
        # candidate gate, True only when its orchestrator permits it), and that run's outcome, handed back beside the gate's result (never inside it: the
        # result is recorded as gate evidence, the formatted bytes are not). False / None on every other validator.
        self.formatter_correction_permitted: bool = False
        self.last_formatter_correction: Optional[MavenFormatterCorrection] = None
        # FS-1A: the structured report destination of the test gate now
        # running (run_tests); the adapters pass it to the runner and record
        # the runner process on it.
        self.test_report_binding: Optional[test_execution.ReportBinding] = None
        # OD-1: the sanitized Git metadata mount resolved once per mounted tree (_bound_git_metadata).
        self._git_metadata_mounts: Dict[str, Any] = {}
        self._gate = "command"
        # OI-142: the view the gate now running executes in (None: in place - not a Git work tree, or contained execution).
        self._gate_view: Optional[GateView] = None
        self._gate_view_binding: Any = None
        # The bound paths the last viewed gate's execution rewrote, replaced or removed IN ITS VIEW (empty: it changed none, or it ran in
        # place). A caller that judges a run by whether its inputs were left alone (the oracles' dependency checks) reads this, because
        # the tree it would re-read is no longer the tree the code ran in.
        self.last_gate_view_changes: Tuple[str, ...] = ()
        # Whether this run may change the repository's toolchain declaration
        # (the caller's structured write scope - see
        # kriya/workflow/toolchain.py::toolchain_declaration_mutable). Set
        # before java_home_override, whose assignment resolves the identity.
        self._toolchain_declaration_mutable = toolchain_declaration_mutable
        self._java_home_override = None
        self.java_home_override = java_home_override
        # 'group:artifact' keys the caller has already determined are
        # explicitly authorized for removal by the goal (kriya/workflow/
        # migration.py::resolve_authorized_dependency_removals) - excluded
        # from the dependency-regression check below. Plain Optional[Iterable
        # [str]] rather than importing that module's own richer type here:
        # kriya/tools/ never depends on kriya/workflow/ anywhere else in this
        # codebase, and this is a deliberately thin, ownership-agnostic
        # boundary rather than a new layering exception. Found live, PRV-05
        # (2026-08-28, run 5): this check used to reject ANY pom.xml
        # dependency removal unconditionally, restoring Gson every time the
        # subtask that owns pom.xml tried to remove it - even though the
        # top-level goal explicitly authorized replacing it. Defaults to
        # None (no exclusions), so every caller that doesn't pass this stays
        # byte-for-byte unchanged - this remains a hard rejection for any
        # dependency removal that ISN'T backed by a resolved, goal-explicit
        # migration.
        self.authorized_dependency_removals = frozenset(authorized_dependency_removals or ())
        # The goal-stated JDK handed to the canonical toolchain owner
        # (kriya/workflow/toolchain.py::_resolve_java_home_override ->
        # resolve_toolchain_selection): under containment it can only move the
        # selected IMAGE, under that owner's authority and conflict rules; it
        # is never an environment variable of a contained command.
        # MA4.4 (control-plane implementation plan) - audit-only. See
        # _run_cmd_with_timeout below; never consulted for enforcement.
        self.execution_policy = ExecutionPolicy()
        # PERF/DEPENDENCY-001 (2026-09-19): one instance of PolymorphicValidator
        # is constructed ONCE per attempt and reused across compile_check/
        # run_tests/run_app_sequence (kriya/workflow/attempt.py's own real
        # construction sites - e.g. line ~6914's `validator`, threaded through
        # every gate in that one attempt) - each of which independently calls
        # _resolve_python_interpreter() -> _ensure_project_venv(), which
        # unconditionally re-ran `pip install` every single call even when
        # nothing changed. This cache is scoped to THIS INSTANCE's own
        # lifetime only (never a module-level/global cache - a fresh
        # PolymorphicValidator, e.g. the next attempt or a different
        # workspace, always starts with an empty cache and performs its own
        # real acquisition) - see _venv_install_signature()'s own docstring
        # for how the key stays correctly invalidated on a real dependency-
        # manifest content change within that lifetime, not merely on
        # `install_args`' own (path-only, content-blind) shape.
        self._venv_install_cache: Dict[Tuple[Any, ...], Tuple[Optional[str], Optional[str]]] = {}
        # Observability counter (task's own "record before/after acquisition
        # count deterministically") - incremented ONLY on a real cache MISS,
        # i.e. only when the expensive pip install subprocess actually ran.
        self.venv_install_attempts = 0
        self.venv_recreations = 0  # VENV-ADDITIVE-REUSE-001: venvs rebuilt because a declared dependency was dropped
        # VERIFICATION-UNIT-ENV-FALLBACK-001: what the last _resolve_python_interpreter() decided - the
        # provenance every Python gate result carries ({requested, actual, path, fallback}; evidence, never an
        # authorization of equivalence) and, when the required environment could not be created, the typed
        # (reason_code, message) the gate reports instead of running anything.
        self.python_interpreter_provenance: Optional[Dict[str, Any]] = None
        self.python_environment_error: Optional[Tuple[str, str]] = None
        self._venv_creation_error: Optional[str] = None

    # --- OI-142: the execution root of a verification gate --------------------------------------------------------------------

    @staticmethod
    def _state_root() -> str:
        from kriya.core.state_paths import ambient_state_directory  # WAVE8 OI-02: the one state-location authority

        return ambient_state_directory()

    def _origin_root(self) -> str:
        """The tree this validator belongs to, also while a gate executes in a view of it: what the execution-environment inputs
        (the project venv, the dependency caches) are keyed by - never the view, which dies with the gate."""
        return self._gate_view.workspace_path if self._gate_view is not None else self.workspace_path

    def _open_gate_view(self) -> Optional[GateView]:
        """A fresh view of the bound tree for the gate about to run, or None when there is nothing to be a view of: the root is not
        a Git work tree (no repository content, no binding), or it is a Kriya-created execution copy that was never one (it is its own
        disposable execution view; containment's ``.git`` mount target in it does not make it a work tree). Contained execution is viewed
        like any other (D2 S3, owner decision 2026-10-24): the view is what the OCI backend mounts as the workspace, so a contained verdict
        describes the bound tree and not the candidate worktree's ignored residue. The project venv is the one execution-environment input
        hoisted outside the view; under containment it is bind-mounted into the view at its mount-relative path (``_venv_mounts``).
        A view that cannot be built or proven raises GateViewError: the gate is refused, never run in place."""
        if self._pinned_non_git or not is_git_work_tree(self.workspace_path):
            return None
        binding = self.tree_binding
        if binding is not None and os.path.realpath(binding.root) != os.path.realpath(self.workspace_path):
            binding = None  # bound to another tree than the one this validator executes in: no identity to prove the copy against
        view = build_gate_view(
            self.workspace_path, state_root=self._state_root(), manifest=binding.view_manifest() if binding is not None else None,
            extra_paths=binding.view_untracked() if binding is not None else (),
            environment_roots=(os.path.join(self.workspace_path, KRIYA_DIRECTORY_NAME, "venv"),),
        )
        self._gate_view, self._gate_view_binding = view, binding
        self._owned_trees.add(os.path.realpath(view.root))
        self.workspace_path = view.root
        return view

    def _enter_gate_scope(self, name: str) -> Optional[GateView]:
        """Before the gate: the bound tree is still the bound tree; then the view this gate opens (None: it runs in the view of the
        gate it is nested in, or in place)."""
        if self.tree_binding is not None:
            self.tree_binding.check(name, "before")
        if self._gate_view is not None:
            return None
        self.last_gate_view_changes = ()
        return self._open_gate_view()

    def _leave_gate_scope(self, name: str, ephemeral: bool) -> Optional[List[str]]:
        """After the gate (also after an error): the view still holds the bound content and nothing unauthorized was created in it;
        the worktree is untouched (nothing reached it by an absolute path). Runtime state the application created is returned."""
        artifacts: Optional[List[str]] = None
        if self._gate_view is not None:
            self.last_gate_view_changes = tuple(self._gate_view.changed_paths())
        if self._gate_view is not None and self._gate_view_binding is not None:
            artifacts = list(self._gate_view_binding.check_view(
                self._gate_view.root, name, output_roots=sorted(self._gate_view.output_roots), ephemeral_untracked=ephemeral))
        if self.tree_binding is not None:
            artifacts = sorted(set(artifacts or []) | set(self.tree_binding.check(name, ephemeral_untracked=ephemeral)))
        return artifacts

    def _close_gate_scope(self, view: Optional[GateView], name: str = "") -> None:
        if view is None:
            return
        # GENERATED-CONTRACT-CONTEXT-001: the build's generated Java sources exist only in this view; the run's sink keeps a bounded,
        # read-only copy for the Developer's context before the view is removed. Observational: a capture failure never changes the gate.
        try:
            generated_sources.capture_from_view(view.root, sorted(view.output_roots), name)
        except Exception as error:  # noqa: BLE001 - reference evidence only; the gate's own verdict is already decided
            logger.warning("Generated-source capture from the %s gate view failed: %s", name, error)
        self.workspace_path = view.workspace_path
        self._gate_view, self._gate_view_binding = None, None
        self._owned_trees.discard(os.path.realpath(view.root))
        view.close()

    @contextlib.contextmanager
    def verification_session(self, name: str):
        """One view for a sequence of steps that is a single verification: Kriya's own build preparation of a finite command and the
        run that consumes its product (OI-142 O1: the product exists only in that view, never as residue in the worktree). Gates
        called inside share the view; the same checks as a gate close it."""
        with self.dependency_cache_scope():
            scope = self._enter_gate_scope(name)
            try:
                try:
                    yield
                except BaseException:
                    self._leave_gate_scope(name, name == RUNTIME_VERIFICATION_GATE)
                    raise
                self._leave_gate_scope(name, name == RUNTIME_VERIFICATION_GATE)
            finally:
                self._close_gate_scope(scope, name)

    @contextlib.contextmanager
    def dependency_cache_scope(self):
        """R3: the lifetime of the dependency layers of one verification scope (see kriya/tools/dependency_cache.py). The OUTERMOST entry opens an empty
        set; nested gates and sessions share it; leaving the outermost removes every layer it created, also after an error. A component that runs
        candidate-controlled commands outside a gate (the authority-bundle run) enters it itself."""
        outermost = self._cache_scope_depth == 0
        if outermost:
            self._discard_project_venv(required=True)
            self._gate_caches = {}
            self._venv_source, self._venv_units = None, ()
            self._bind_source_recovery = None
        self._cache_scope_depth += 1
        try:
            yield
        finally:
            self._cache_scope_depth -= 1
            if outermost:
                caches, self._gate_caches = self._gate_caches or {}, None
                for path in caches.values():
                    remove_ephemeral_cache(path)
                units, self._venv_source, self._venv_units = self._venv_units, None, ()
                for path in units:
                    remove_ephemeral_cache(path)
                self._discard_project_venv(required=False)

    def _discard_project_venv(self, *, required: bool) -> None:
        """R3 (Python): the project venv lives exactly as long as the outermost verification scope that builds it. A venv an earlier scope, attempt or
        Kriya version left behind was written by candidate-controlled install hooks and is unprovenanced: removed on entry (``required``: one that cannot
        be removed is the typed refusal PROJECT_VENV_NOT_DISCARDED, never reused) and again on exit (best effort: the next entry settles it). The
        scope's memo of what was installed goes with it. Called only when no view is open, so ``workspace_path`` is the origin tree."""
        self._venv_install_cache.clear()
        self._venv_creation_error = None
        try:
            gone = discard_project_venv(self.workspace_path)
        except OSError as error:
            gone, detail = False, str(error)
        else:
            detail = "it is still present"
        if not gone:
            if required:
                raise DependencyCacheError(PROJECT_VENV_NOT_DISCARDED, f"the project venv under {self.workspace_path} could not be removed ({detail})")
            logger.warning("The project venv under %s could not be removed at the end of its scope (%s); the next scope refuses until it is", self.workspace_path, detail)

    _DECLARED_OUTPUT_LIMIT_BYTES = 16 * 1024 * 1024

    def _stage_declared_directory(self, relative_dir: str) -> Tuple[str, ...]:
        """A DECLARED input of this gate: Kriya's own staging directory under ``.kriya/`` (the acceptance runner, its ini and request),
        copied from the tree it was staged in into the view at the same relative path. Returns the names staged ((), when the gate
        runs in place)."""
        view = self._gate_view
        if view is None:
            return ()
        parts = relative_dir.split(os.sep)
        if os.path.isabs(relative_dir) or ".." in parts or parts[0] != KRIYA_DIRECTORY_NAME:
            raise GateViewError(GATE_VIEW_UNAVAILABLE, f"{relative_dir} is not a Kriya staging directory a gate may import")
        source = os.path.join(view.workspace_path, relative_dir)
        shutil.copytree(source, os.path.join(view.root, relative_dir), symlinks=True)
        return tuple(sorted(os.listdir(source)))

    def _collect_declared_outputs(self, relative_dir: str, staged: Sequence[str]) -> None:
        """The DECLARED outputs of this gate: the regular files the run wrote beside its staged inputs (the acceptance
        ``observations.json``) are copied back to the staging directory they came from; a staged input is never replaced, and
        nothing else leaves the view."""
        view = self._gate_view
        if view is None:
            return
        produced = os.path.join(view.root, relative_dir)
        if not os.path.isdir(produced):
            return
        for name in sorted(os.listdir(produced)):
            path = os.path.join(produced, name)
            if name in staged or os.path.islink(path) or not os.path.isfile(path) \
                    or os.path.getsize(path) > self._DECLARED_OUTPUT_LIMIT_BYTES:
                continue
            shutil.copy2(path, os.path.join(view.workspace_path, relative_dir, name))

    def _get_pom_dependencies(self, pom_path: str) -> List[str]:
        return get_pom_dependencies(pom_path)

    def _java_reactor_modules_missing_compiled_output(
        self, files: List[str], reactor_modules: List[str],
    ) -> List[str]:
        """P7 production-validation (2026-09-07): for a genuine Maven
        multi-module reactor, returns the distinct OWNING module names among
        `files`' real .java candidates whose own <module>/target/classes
        contains no .class file - the modules that actually needed to
        compile something for THIS candidate set, and didn't.

        Deliberately does NOT require every declared reactor module to
        contain .class files - a module can legitimately be interfaces-
        only, resources-only, packaging=pom, or otherwise produce no
        bytecode for this specific candidate set (confirmed live in the
        very repo this fix was built against - modular-app's own `app`
        aggregator module has no src/ at all). Only modules that actually
        OWN one of the given candidate .java files are checked - a stronger,
        more precise proof than "some declared module produced some class
        somewhere," and one that can never be satisfied by stale output left
        over in an unrelated module."""
        owning_modules = set()
        for f in files:
            if not f.endswith(".java"):
                continue
            for module in reactor_modules:
                prefix = module.rstrip("/") + "/"
                if f.startswith(prefix):
                    owning_modules.add(module)
                    break
        missing = []
        for module in sorted(owning_modules):
            classes_dir = os.path.join(self.workspace_path, module, "target", "classes")
            compiled_anything = False
            if os.path.isdir(classes_dir):
                for _dirpath, _dirnames, filenames in os.walk(classes_dir):
                    if any(fn.endswith(".class") for fn in filenames):
                        compiled_anything = True
                        break
            if not compiled_anything:
                missing.append(module)
        return missing

    def _venv_install_signature(self, install_args: List[str]) -> Tuple[Any, ...]:
        """PERF/DEPENDENCY-001: a cache key that correctly invalidates when
        the underlying dependency MANIFEST'S REAL CONTENT changes, not
        merely when `install_args`' own shape stays the same. The
        requirements.txt branch's install_args is `["-r", <path>]` - a
        PATH, which does not itself change on a content edit (a retry that
        just edited requirements.txt would otherwise get a stale cache hit)
        - so this hashes that file's current bytes instead. The
        pyproject.toml branch's install_args IS already a flat list of
        dependency specifiers freshly re-parsed from the file on every
        _resolve_python_interpreter() call (_pyproject_dependencies), so
        its own tuple form is already a correct, content-derived key with
        no extra hashing needed."""
        if len(install_args) == 2 and install_args[0] == "-r":
            req_path = install_args[1]
            full = req_path if os.path.isabs(req_path) else os.path.join(self.workspace_path, req_path)
            try:
                with open(full, "rb") as fh:
                    digest = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                digest = "unreadable"
            return ("-r", digest)
        return tuple(install_args)

    def _ensure_project_venv(self, install_args: List[str]) -> Tuple[Optional[str], Optional[str]]:
        """PERF/DEPENDENCY-001 (2026-09-19): instance-scoped memoization
        wrapper over _ensure_project_venv_impl() (the real, unmodified
        implementation below) - see this class's own __init__ docstring
        comment for why instance scope (never global/cross-workspace) is
        the correct, safe boundary. Caches the EXACT (venv_python,
        install_error) tuple _ensure_project_venv_impl() returned,
        including a genuine failure - the alternative (re-running a 300s-
        timeout-bounded `pip install` a second/third time in the SAME
        attempt against byte-identical manifest content, which pip would
        resolve identically) burns real wall-clock time for a
        deterministically identical outcome, never a "failure silently
        becomes success" risk (the cached value IS the real, already-
        observed outcome, verbatim - not re-derived or reinterpreted)."""
        if self._cache_scope_depth == 0:
            # R3 (Python): a venv built outside a verification scope would be discarded when the next scope opens, so whatever asked for it would find nothing
            # (MEASURED: the managed-service admission grounded its interpreter before its session opened). Never created, never half-used.
            raise DependencyCacheError(
                DEPENDENCY_CACHE_SCOPE_REQUIRED,
                "the project venv was asked for outside a verification scope (a gate, a verification session or an authority run)")
        signature = self._venv_install_signature(install_args)
        if signature in self._venv_install_cache:
            return self._venv_install_cache[signature]
        result = self._ensure_project_venv_impl(install_args)
        self._venv_install_cache[signature] = result
        return result

    def _ensure_project_venv_impl(self, install_args: List[str]) -> Tuple[Optional[str], Optional[str]]:
        """Creates (if not already present) a project-local virtual environment
        under .kriya/venv and pip-installs `install_args` into it, so a Python
        goal needing a real third-party package can actually be tested -
        PolymorphicValidator otherwise runs tests via sys.executable (KRIYA'S
        OWN interpreter), which only has whatever Kriya itself depends on
        installed. The same class of gap Ruby's `bundle install` fix closed for
        that stack (2026-08-04) - a structurally unwinnable quality gate the
        model's own code correctness can never fix.

        `install_args` is whatever should follow `pip install -q` - either
        `["-r", requirements_path]` (requirements.txt) or a flat list of PEP
        621 dependency specifiers (pyproject.toml, see _pyproject_dependencies)
        - both are just argv fragments to the SAME pip invocation, so this
        method doesn't need to know or care which manifest shape produced them.

        Deliberately installs into an ISOLATED venv, not sys.executable
        directly: pip-installing an arbitrary generated project's dependencies
        straight into Kriya's OWN environment risks breaking Kriya itself (e.g.
        downgrading a package version Kriya's own pyproject.toml needs).

        Lives inside the (already git-untracked, worktree-scoped) .kriya/
        directory - reused across retries within the same run the same way the
        worktree itself is, and cleaned up the same way (git clean -fd) once
        the worktree is reset for reuse by a later, unrelated run.

        Returns (venv_python_path, None) on success. Returns (None, None) if
        venv CREATION itself fails - an infrastructure problem, not something
        a code retry can fix; the reason is kept in ``_venv_creation_error``
        and _resolve_python_interpreter() reports it typed
        (PYTHON_ENVIRONMENT_UNAVAILABLE, VERIFICATION-UNIT-ENV-FALLBACK-001)
        - never a substitute interpreter for a workspace that required its
        own environment. Returns (None, error_message) if the actual `pip
        install` fails - a real dependency problem (e.g. a nonexistent
        package/version the model wrote), which the caller fails the gate on
        so the retry loop sees it, mirroring the Ruby bundle-install
        precedent exactly."""
        # SEC-001-P6 Stage 3 (2026-09-11): execution-environment-aware venv
        # creation/reference - the ONE thing this needed to NOT be is a
        # host-path-translation hack (this stage's own explicit
        # instruction). Kriya's own `sys.executable` is a host macOS/ARM64
        # binary that does not exist inside a Linux container at all; a
        # host-ABSOLUTE venv_dir handed to a container's own `venv`
        # invocation would be created under that literal path INSIDE the
        # container's ephemeral rootfs (no /Users tree exists there) - NOT
        # under the persisted workspace bind mount - since the container
        # has no knowledge of what that host path even means. The fix is
        # not translation, it's using paths that are ALREADY correct in
        # both modes: `venv_dir_host` (used for every `os.path.exists`
        # check - Kriya itself always inspects the real, shared host
        # directory, contained or not) versus a workspace-RELATIVE path
        # (used as the actual command argv, resolved by whichever `cwd`/
        # `-w` the command already runs under - `self.workspace_path` on
        # the host, the OCI backend's own fixed container workdir when
        # contained - exactly the same mechanism `cwd=self.workspace_path`
        # already relies on for every other command this class runs).
        # PYTHON-VENV-SOURCE-REUSE-001 (view-backed execution): the venv is built into, marked in and read from the HOST source this scope owns (``_venv_source``, allocated below for every
        # creation attempt), never from ``<origin>/.kriya/venv``: removing and recreating one host pathname that is bind-mounted into containers within moments is what MEASURED as transient
        # creation failures under load. A gate that executes in place has no view and no bind source: its venv stays inside the workspace mount, unchanged.
        view_backed = self._gate_view is not None
        if view_backed and self._venv_source is not None:
            self._require_scope_owned_venv_source(self._venv_source)  # a source that vanished or was swapped is a typed failure, never silently rebuilt after approval
        venv_dir_host = self._venv_source if view_backed else os.path.join(self._origin_root(), ".kriya", "venv")
        venv_python_host = os.path.join(venv_dir_host, "bin", "python") if venv_dir_host else None
        venv_relative = os.path.join(".kriya", "venv")
        venv_python_relative = PROJECT_PYTHON_INTERPRETER
        create_interpreter = "python3"
        create_target = venv_relative
        venv_python = venv_python_relative
        # LINUX-OCI-VENV-INTERPRETER-001: a venv created INSIDE a container
        # links bin/python to the container's interpreter (e.g.
        # /usr/local/bin/python3), which need not exist on the host - only
        # the link itself is the host-visible evidence. os.path.exists
        # follows it: it held on macOS only because Homebrew happens to
        # install /usr/local/bin/python3, and on a Linux host every contained
        # venv was judged "failed" and silently replaced by an interpreter
        # without the project's dependencies.
        def venv_present(path: Optional[str]) -> bool:
            return path is not None and os.path.lexists(path)

        # VENV-ADDITIVE-REUSE-001 (BACKEND-READINESS-004, CONFIRMED by a real pip
        # measurement): the venv persists across attempts and `pip install`
        # never uninstalls, so a candidate that REMOVES a declared dependency
        # its code still imports would pass the test gate against the earlier
        # attempt's install while a fresh install fails. The specifiers last
        # installed are recorded beside the venv (host-visible marker); when the
        # new declaration drops any of them the venv is recreated from nothing.
        declared = _declared_specifiers(self.workspace_path, install_args)
        previous = _installed_specifiers(venv_dir_host) if venv_dir_host else None
        if venv_present(venv_python_host) and (previous is None or not set(previous) <= set(declared)):
            # Review F5: a venv whose installed set is unknown (no marker: created
            # before this mechanism, or its marker could not be written) is never
            # trusted - it may already hold a removed package - and is rebuilt once.
            if previous is None:
                logger.info("Project venv recreated: its installed dependency set is unknown (no marker)")
            else:
                logger.info("Project venv recreated: the declared dependency set dropped %s",
                            sorted(set(previous) - set(declared)))
            if view_backed:
                self._venv_source = venv_dir_host = venv_python_host = None  # released, not removed: the unit stays owned until the scope ends, and the rebuild below gets a NEW one
            else:
                shutil.rmtree(venv_dir_host, ignore_errors=True)
            self.venv_recreations += 1

        if not venv_present(venv_python_host):
            # WAVE8-PY-RUNTIME-ONLY-VENV-BOOTSTRAP-001: the environment is created HERE, by whichever gate needs it first (a runtime-only plan has no earlier test gate to
            # do it), and creation is a container run over a freshly made bind-mount target - an infrastructure step that can fail transiently under load (MEASURED: two
            # runtime-only runs failed with `ensurepip` exit 1 / an empty venv, the same goal then passed with no change, and the identical container run succeeded
            # 12 of 12 when repeated on a quiet host). So creation gets ONE bounded retry from nothing - the partial directory is removed and the mount target remade - and
            # still fails closed, with BOTH attempts' errors, when the second attempt fails too. Nothing about WHAT is verified changes: a venv that exists is used as before.
            errors: List[str] = []
            for attempt in range(1, VENV_CREATION_ATTEMPTS + 1):
                try:
                    if view_backed:
                        # EVERY attempt (the first, the retry, a rebuild) is given a source no container has ever been bound to: the earlier unit is kept, not removed and recreated.
                        venv_dir_host = self._allocate_venv_source()
                        venv_python_host = os.path.join(venv_dir_host, "bin", "python")
                    elif attempt > 1:
                        shutil.rmtree(venv_dir_host, ignore_errors=True)
                    create_res = self._run_cmd_with_timeout(
                        [create_interpreter, "-m", "venv", create_target], cwd=self.workspace_path, timeout=60, venv_writable=True,
                    )
                    if create_res["returncode"] == 0 and venv_present(venv_python_host):
                        break
                    errors.append(f"`{create_interpreter} -m venv` exited {create_res['returncode']}: {create_res['stderr']}")
                except Exception as e:
                    errors.append(f"`{create_interpreter} -m venv` could not be invoked: {e}")
                logger.warning(f"Failed to create project-local venv at {venv_dir_host} (attempt {attempt} of {VENV_CREATION_ATTEMPTS}): {errors[-1]}")
            else:
                self._venv_creation_error = " | ".join(f"attempt {n}: {e}" for n, e in enumerate(errors, 1)) if len(errors) > 1 else errors[0]
                if view_backed:
                    self._venv_source = None  # no venv exists for this scope: nothing is bound to the failed unit (it stays owned until the scope ends)
                return None, None
        self._venv_creation_error = None

        # PERF/DEPENDENCY-001 (2026-09-19): this method (the real
        # implementation, only ever reached through _ensure_project_venv()'s
        # own caching wrapper above on a genuine cache MISS) still re-runs on
        # every call whose manifest content actually differs from the last
        # one this instance observed - a retry that just edited requirements.
        # txt/pyproject.toml correctly reaches here again (a different cache
        # key), and pip itself is a fast no-op when its OWN dependency
        # resolution finds nothing to do. What no longer happens is
        # re-running this exact subprocess for byte-identical manifest
        # content within the same instance's lifetime (e.g. compile_check
        # then run_tests then run_app_sequence, all in one attempt).
        # network=UNRESTRICTED (SEC-001-P6 Stage 2): this is the ACQUISITION
        # step - a no-op under contained_execution_required=False (default
        # network stays irrelevant there), and under containment this is
        # the one call in this method that genuinely needs to reach a
        # package registry; still fully filesystem/process-contained.
        # acquisition=True (SEC-007, 2026-09-12): pip resolving/building a
        # real dependency tree gets the separate, more generous acquisition
        # resource authority - never the (possibly deliberately very
        # tight) target-code cap this same run may be using to bound a
        # suspected-hostile application.
        self.venv_install_attempts += 1
        install_res = self._run_cmd_with_timeout(
            [venv_python, "-m", "pip", "install", "-q", *install_args, "pytest"],
            cwd=self.workspace_path, timeout=300, network=NetworkAuthority.DEPENDENCY_REGISTRY_ONLY, acquisition=True, venv_writable=True,
        )
        log_acquisition_outcome(
            "python", f"pip install {' '.join(install_args)}",
            returncode=install_res["returncode"], timed_out=install_res.get("timeout", False),
        )
        if install_res.get("target_started") is False:
            # R-13: the install container never started, so pip judged nothing: this is the environment's failure (PYTHON_ENVIRONMENT_UNAVAILABLE through the resolver's
            # typed outcome), never an ``install_error`` - that value means pip itself rejected the declared dependencies, a possibly code-fixable candidate fact.
            self._venv_creation_error = (f"`pip install {' '.join(install_args)}` did not start in its container ({BACKEND_TARGET_NOT_STARTED}): "
                                         f"{install_res.get('stderr', '')}").rstrip()
            if view_backed:
                self._venv_source = None
            return None, None
        if install_res["returncode"] != 0:
            return None, (
                f"'pip install {' '.join(install_args)}' failed:\n{install_res['stdout']}\n{install_res['stderr']}"
            )
        _record_installed_specifiers(venv_dir_host, declared)
        return venv_python, None

    def _resolve_python_interpreter(self) -> Tuple[str, Optional[str]]:
        """Resolves which Python interpreter Python subprocesses for this
        workspace should use - shared by run_tests() and run_app_sequence()/
        run_app() so a goal needing a real third-party package (e.g. Django)
        gets the SAME isolated, dependency-installed interpreter for both its
        test gate and its Runtime Verification gate, not just the test gate.
        Confirmed live, 2026-08-07 (django_healthcheck_gap, after the
        RepositoryAnalyzer manage.py-hallucination fix let this goal reach
        Runtime Verification for the first time): the isolated venv from
        run_tests()'s own fix was never reused here - run_verification still
        ran via sys.executable directly, hitting the identical
        'No module named django' failure one gate later.

        Returns (interpreter_path, install_error). interpreter_path is
        sys.executable when there's no requirements.txt/pyproject.toml
        dependency declaration. install_error is set ONLY when `pip install`
        of THIS project's own declared dependencies genuinely failed (a real,
        potentially code-fixable dependency problem, e.g. a bad package pin)
        - the caller should treat that as a hard failure rather than silently
        proceeding with an interpreter missing the dependencies the goal
        actually needs.

        VERIFICATION-UNIT-ENV-FALLBACK-001 (BACKEND-FINAL-CLOSURE-005): when
        the workspace REQUIRES its own environment (a dependency declaration,
        or containment's pytest venv) and that venv cannot be CREATED, the
        failure is no longer degraded into the default interpreter: it is
        recorded as ``python_environment_error`` = (PYTHON_ENVIRONMENT_
        UNAVAILABLE, message) and every caller reports it typed (the gate's
        ``environment_reason_code``, the verification_infrastructure_failure
        stop) instead of running anything - Kriya's own sys.executable on the
        host, or the bare container python3, must never produce an
        authoritative verdict for such a workspace. Every call also records
        ``python_interpreter_provenance`` ({requested, actual, path,
        fallback}) for the result: evidence of which environment produced a
        verdict, never an authorization of equivalence.

        requirements.txt takes priority when both exist (today's
        pre-existing behavior, unchanged); pyproject.toml (PRV-17,
        2026-09-03) is the fallback for a "Python packaging conventions"
        goal that declares dependencies there instead - see
        _pyproject_dependencies' own docstring for the live incident this
        closes: a goal declaring Django only in pyproject.toml got a bare
        sys.executable with nothing installed, so every attempt's test gate
        failed with `ModuleNotFoundError: No module named 'django'`
        regardless of source-file correctness."""
        # SEC-001-P6 Stage 3: the "no project-local venv" fallback must
        # also be execution-environment aware - Kriya's own `sys.executable`
        # (host mode) versus a generic "python3" token resolved by the
        # container image's own PATH (contained mode).
        #
        # CONTAINED-PYTHON-TEST-GATE-001 (2026-10-07, blind cohort T1/T4/T5):
        # a project with no requirements.txt/pyproject.toml dependency
        # declaration used to fall back to that bare container "python3",
        # which has no pytest - so under the production profile the tests
        # gate ran ZERO tests on both the baseline and every candidate
        # (`ModuleNotFoundError: No module named 'pytest'`), every run
        # stopped REGRESSION_UNATTRIBUTED, and a correct candidate was
        # rejected (T1). Under containment such a project now gets the same
        # project-local venv the manifest branches build (`python3 -m venv`
        # + `pip install -q pytest` under DEPENDENCY_REGISTRY_ONLY, memoized
        # per run); a venv-creation failure keeps the bare token (fail
        # closed as before: no report, never a false pass). Host mode is
        # unchanged: sys.executable has pytest. The resolver is shared with
        # run_app_sequence()/run_app(), so runtime verification gets the
        # same venv.
        default_interpreter = "python3"
        from kriya.tools.dependency_execution import PYTHON_ENVIRONMENT_UNAVAILABLE

        def _resolved(requested: str, actual: str, path: str) -> Tuple[str, Optional[str]]:
            self.python_environment_error = None
            self.python_interpreter_provenance = {"requested": requested, "actual": actual, "path": path, "fallback": False}
            return path, None

        def _venv_outcome(venv_python: Optional[str], install_error: Optional[str]) -> Tuple[str, Optional[str]]:
            if install_error:
                self.python_environment_error = None
                self.python_interpreter_provenance = {"requested": "project_venv", "actual": None, "path": None,
                                                      "fallback": False}
                return default_interpreter, install_error
            if venv_python:
                return _resolved("project_venv", "project_venv", venv_python)
            # The required environment could not be created: typed, nothing runs (the returned token is never
            # used by a caller that honours python_environment_error, which every gate does).
            message = (f"{PYTHON_ENVIRONMENT_UNAVAILABLE}: the project's verification environment (.kriya/venv) could "
                       "not be created, so no interpreter can produce an authoritative verdict for this workspace; "
                       "nothing about the candidate was observed, so this is not a code failure. "
                       f"{self._venv_creation_error or 'the venv was not created'}")
            self.python_environment_error = (PYTHON_ENVIRONMENT_UNAVAILABLE, message)
            self.python_interpreter_provenance = {"requested": "project_venv", "actual": None, "path": None,
                                                  "fallback": False}
            return default_interpreter, None

        requirements_path = os.path.join(self.workspace_path, "requirements.txt")
        if os.path.exists(requirements_path) and _has_real_requirements(requirements_path):
            # SEC-001-P6 Stage 3: the host-absolute requirements_path (used
            # for the existence/content check just above, which is always a
            # real Kriya-side/host filesystem read regardless of mode) is
            # meaningless as a PIP ARGUMENT inside the container - only
            # switched to a workspace-relative "requirements.txt" when
            # contained; host mode keeps passing the exact absolute path
            # unchanged (existing test coverage pins this exact argv shape,
            # and there is no reason to touch behavior that already works).
            return _venv_outcome(*self._ensure_project_venv(["-r", "requirements.txt"]))
        pyproject_path = os.path.join(self.workspace_path, "pyproject.toml")
        if os.path.exists(pyproject_path):
            dependencies = _pyproject_dependencies(pyproject_path)
            if dependencies:
                return _venv_outcome(*self._ensure_project_venv(dependencies))
        # No dependency declaration at all (CONTAINED-PYTHON-TEST-GATE-001):
        # a venv with pytest only, through the same acquisition path - required all the same.
        return _venv_outcome(*self._ensure_project_venv([]))

    def _detect_stack(self) -> str:
        """Determines if the workspace uses Python, Java, or Ruby - or "unknown"
        for anything else (JS/TS, Go, Rust, C#, ...). Python used to be the blind
        default for anything not Java/Ruby, which meant a genuinely unsupported
        stack silently ran the Python compile-check branch, matched zero .py
        files, and reported a false-positive "Python files compiled successfully"
        - a quality gate that never actually checked anything. Python is now
        detected the same way Java/Ruby are, by real markers, so "no markers
        matched" is distinguishable from "this is a Python project"."""
        # Delegates to the pure module-level detection above: the approval subject derivation asks the same question without a validator.
        return detect_workspace_stack(self.workspace_path)

    def _has_any_java_file(self) -> bool:
        """Recognize standalone Java sources without requiring build metadata."""
        return JAVA.has_sources(self.workspace_path)

    def _has_any_py_file(self) -> bool:
        """Recognize standalone Python sources without packaging metadata."""
        return PYTHON.has_sources(self.workspace_path)

    def _audit_run_command(self, cmd: List[str], cwd: str) -> None:
        """MA4.4 - ExecutionPolicy consultation, mirroring kriya/core/llm.py's
        _audit_llm_network_access (MA4.3): the decision is logged, never
        branched on for ALLOW/ALLOW_SANDBOXED/REQUIRE_APPROVAL/most DENY
        reasons - those can never affect whether ProcessController actually
        runs `cmd`. kriya/tools/validate.py's own PolymorphicValidator is
        the ONLY real ProcessController call site in Kriya today.

        MA7.3 (2026-08-24): kriya.policy.enforcement.enforce_hard_invariants
        now really raises PolicyDeniedError for one specific DENY reason_code
        here - COMMAND_SUDO_DENIED - the same narrow, explicitly-authorized
        real-enforcement pattern as kriya/policy/filesystem.py's
        AuthorizedFileWriter. Deliberately NOT COMMAND_NOT_ALLOWLISTED - MA4.4's
        narrow starter allowlist denies plenty of real, legitimate compile/test
        commands across supported stacks that just aren't on that short list
        yet, and turning THAT into a real gate would break real generation
        runs. `cmd` here is always constructed by this class's own stack-
        detection logic (mvn/gradle/pytest/npm/...), never from untrusted
        model/tool output, so COMMAND_SUDO_DENIED firing here is real
        defense-in-depth for a future bug, not the closure of a currently-live
        gap - it should structurally never trigger today. PolicyDeniedError
        propagates out of this function (this function's caller,
        _run_cmd_with_timeout, has no try/except of its own around this call,
        so a raise here genuinely prevents the real subprocess from running);
        every other exception is still caught and logged, exactly as before.

        MA4.7 - also issues a SECOND, separately-classified audit request
        (INSTALL_PACKAGE, not RUN_COMMAND) whenever `cmd` looks like a
        package-manager install invocation (extract_install_package_target -
        real, live examples at this exact call site: _ensure_project_venv's
        `pip install -r requirements.txt`, run_tests' Ruby path's `bundle
        install --path vendor/bundle`). Per design doc section 26 ("treat
        package installation as a supply-chain action, not just another
        command"), this gets its own dedicated policy-stage reasoning
        (kriya/policy/execution.py's _check_package_supply_chain) instead of
        blending into the generic command-allowlist's COMMAND_NOT_ALLOWLISTED
        signal - still audit-only (no INSTALL_PACKAGE reason_code is in
        HARD_ENFORCED_REASON_CODES)."""
        try:
            result = enforce_hard_invariants(
                self.execution_policy,
                ActionRequest(action_type=ActionType.RUN_COMMAND, command=tuple(cmd), workspace_path=cwd),
            )
            logger.debug(
                "MA4 policy audit: RUN_COMMAND '%s' -> %s (%s)",
                " ".join(cmd), result.decision.value, result.reason_code,
            )
        except PolicyDeniedError:
            raise
        except Exception as e:
            logger.debug("MA4 policy audit call failed (ignored, audit-only): %s", e)

        try:
            install_target = extract_install_package_target(tuple(cmd))
            if install_target:
                install_result = self.execution_policy.evaluate(
                    ActionRequest(action_type=ActionType.INSTALL_PACKAGE, target=install_target, workspace_path=cwd)
                )
                logger.debug(
                    "MA4 policy audit (not enforced): INSTALL_PACKAGE '%s' -> %s (%s)",
                    install_target, install_result.decision.value, install_result.reason_code,
                )
        except Exception as e:
            logger.debug("MA4 policy audit call failed (ignored, audit-only): %s", e)

    @property
    def java_home_override(self) -> Optional[str]:
        return self._java_home_override

    @java_home_override.setter
    def java_home_override(self, value: Optional[str]) -> None:
        """Production callers pick the goal-stated JDK AFTER construction
        (workflow.py/attempt.py assign this attribute), so the contained
        toolchain identity is re-resolved on every assignment - otherwise a
        goal-stated JDK would be ignored under containment and the
        repository-vs-JDK mismatch refusal could never fire."""
        self._java_home_override = value
        self._resolve_toolchain_identity()

    @property
    def toolchain_declaration_mutable(self) -> bool:
        return self._toolchain_declaration_mutable

    @toolchain_declaration_mutable.setter
    def toolchain_declaration_mutable(self, value: bool) -> None:
        self._toolchain_declaration_mutable = bool(value)
        self._resolve_toolchain_identity()

    def _resolve_toolchain_identity(self) -> None:
        """PRD-011: stack ownership remains in _detect_stack(); contained
        execution only resolves a versioned OCI profile from that one
        decision plus the selected JDK. Runs before any subprocess can start
        and raises (a ContainmentSetupError) for unsupported/conflicting
        requirements - never a host-tool fallback."""
        self.toolchain_identity = resolve_toolchain_selection(
            self.workspace_path, self.stack, baseline_path=self.original_workspace_path,
            java_home_override=self._java_home_override,
            declaration_mutable=self._toolchain_declaration_mutable,
        )

    def declare_execution_copy(self, created_path: str) -> None:
        """The CREATOR of a Kriya-owned, disposable, git-less copy of a project declares it here, on the validator it built over that copy.

        ``created_path`` is the copy the caller created; it must be this validator's own tree (a factory that returned a validator over anything else is a
        programming error, not a declaration). Never accepted for the run's original/canonical workspace. A copy that is already a Git work tree needs
        nothing (there is no classification to pin). After this, the tree may be given a ``.git`` mount target by containment; every other git-less tree
        is still refused (``GIT_METADATA_TARGET_NOT_OWNED``)."""
        own = os.path.realpath(self.workspace_path)
        if os.path.realpath(created_path) != own:
            raise ValueError(f"declare_execution_copy: {created_path!r} is not this validator's tree ({self.workspace_path!r})")
        if self.original_workspace_path is not None and os.path.realpath(self.original_workspace_path) == own:
            raise ValueError("declare_execution_copy: the run's original workspace is never an execution copy")
        if is_git_work_tree(self.workspace_path):
            return
        self._pinned_non_git = True
        self._owned_trees.add(own)

    def external_execution(self) -> ExternalExecutionDecision:
        """The canonical decision (kriya/tools/containment.py) for this validator's external workloads - the ONE answer every containment-dependent
        path of this class and of the capabilities that run through it asks, evaluated at the call (never cached: the configuration is the input)."""
        return decide_external_execution(self.autonomy_cfg, subject="PolymorphicValidator")

    def build_containment_profile_and_backend(
        self, *, network: NetworkAuthority = NetworkAuthority.DENIED,
        dependency_cache_path: Optional[str] = None, dependency_cache_writable: bool = False,
        acquisition: bool = False, workspace_path: Optional[str] = None, venv_writable: bool = False,
    ) -> Tuple[Optional[ContainmentProfile], Optional[ContainmentBackend]]:
        """SEC-001-P6 (2026-09-11): the real-containment counterpart to
        `build_subprocess_env_and_preexec`, gated by
        `autonomy_cfg.contained_execution_required` (default False -
        "existing behavior must remain compatible when containment is not
        required" is preserved exactly by staying on the raw env/preexec_fn
        path below until this is explicitly opted into).

        PRD-011: the existing `_detect_stack()` result is resolved once to
        a versioned ToolchainIdentity and carried on the profile. The OCI
        backend verifies the actual runtime and image content digest before
        execution; it never installs a JDK/compiler dynamically and never
        falls back to host tools on a mismatch.

        SECOND residual limitation, CLOSED this pass (SEC-001-P6 Stage 3,
        2026-09-11): `_ensure_project_venv`/`_resolve_python_interpreter`
        are now execution-environment aware - contained mode creates the
        venv with the container's own "python3" (never Kriya's host
        `sys.executable`, which does not exist inside a Linux container)
        and references it by a workspace-relative path
        (`.kriya/venv/bin/python`), resolved by whichever cwd/workdir the
        command already runs under - the SAME mechanism already used for
        every other contained command, not a host-path-translation hack.
        Proven end-to-end through the real `run_tests()` entry point, see
        tests/test_validate_oci.py.

        `network` (SEC-001-P6 Stage 2, 2026-09-11): defaults to DENIED
        (the execution-phase posture every OTHER contained command in this
        class uses) - `_ensure_project_venv`'s own `pip install` call is
        the one exception, passing UNRESTRICTED explicitly (it is a real
        dependency-ACQUISITION step, not execution of already-resolved
        code, matching kriya/tools/dependency_execution.py's own
        acquisition/execution split - still fully filesystem/process-
        contained throughout, only network differs).

        `acquisition` (SEC-007, 2026-09-12): explicit resource-authority
        selector - True routes cpu_seconds/memory_mb from
        `autonomy_cfg.acquisition_cpu_seconds`/`acquisition_memory_mb`
        instead of `sandbox_cpu_seconds`/`sandbox_memory_mb`. Deliberately
        a caller-supplied flag, never inferred from `network`/goals/command
        text (Invariant: do not infer acquisition trust merely from
        command text) - every call site that constructs an acquisition
        request already knows it's doing so structurally (it's calling a
        dedicated acquisition helper, not guessing from what the command
        looks like). Filesystem/environment/network containment and the
        containment MECHANISM itself are completely unchanged either way -
        only which resource-limit numbers land on the same
        `ContainmentProfile.cpu_seconds`/`memory_mb` fields that already
        existed; no parallel containment/execution code path is
        introduced (Invariant: do not duplicate containment execution
        code)."""
        decision = self.external_execution()
        backend = decision.backend()  # D2 S2: typed refusal first when containment is mandatory and the backend provides no isolation
        if acquisition:
            cpu_seconds = self.autonomy_cfg.acquisition_cpu_seconds
            memory_mb = self.autonomy_cfg.acquisition_memory_mb
        else:
            cpu_seconds = self.autonomy_cfg.sandbox_cpu_seconds
            memory_mb = self.autonomy_cfg.sandbox_memory_mb
        # SEC-006 (2026-09-12): the ONLY place destination authority enters
        # a real ContainmentProfile for this validator - always
        # AutonomyConfig.acquisition_registry_hosts (already normalized/
        # validated by its own field_validator), NEVER derived from the
        # command/goal/repository content about to run. A caller cannot
        # widen this by passing its own host list; there is no parameter
        # for that.
        network_destinations: Tuple[str, ...] = (
            tuple(self.autonomy_cfg.acquisition_registry_hosts)
            if network is NetworkAuthority.DEPENDENCY_REGISTRY_ONLY else ()
        )
        resolved_workspace_path = workspace_path or self.workspace_path
        # D2 S3: the export is bound to the checkout the gate verifies; a gate view holds no `.git`, so it is keyed by the origin it is a view of.
        git_metadata = self._bound_git_metadata(self._origin_root() if self._is_gate_view_root(resolved_workspace_path) else resolved_workspace_path)
        self._prepare_git_metadata_target(resolved_workspace_path, git_metadata)
        protected = self._protected_artifact_mounts(dependency_cache_path, backend)
        profile = ContainmentProfile(
            trust_class=TrustClass.UNTRUSTED_EXECUTION,
            # D2B: a tooling-only acquisition mounts an empty Kriya-owned
            # directory instead of the candidate (never anything wider).
            workspace_path=resolved_workspace_path,
            network=network,
            network_destinations=network_destinations,
            registry_mirror=self.autonomy_cfg.acquisition_registry_mirror if network is NetworkAuthority.DEPENDENCY_REGISTRY_ONLY else None,
            env_allowlist=self.autonomy_cfg.sandbox_env_allowlist,
            cpu_seconds=cpu_seconds,
            memory_mb=memory_mb,
            dependency_cache_paths=[dependency_cache_path] if dependency_cache_path else [],
            dependency_cache_writable=dependency_cache_writable,
            toolchain_identity=self.toolchain_identity,
            git_metadata=git_metadata,
            additional_mounts=self._venv_mounts(resolved_workspace_path, writable=venv_writable) + protected,
        )
        return profile, backend

    # SO-1R (MAVEN-DEPENDENCY-SEED-002): the goal sets one seed is acquired for and proven complete against, over the committed base. ``package``
    # with tests skipped resolves the compile, test-compile and packaging lifecycles (the gates' compile, the candidate promotion's jar); ``test``
    # runs with Surefire's zero-test selector (providers resolved, no test executed - MAVEN-TEST-ACQUISITION-NO-TESTS-001).
    _SEED_GOAL_SETS = (("clean", "package", "-DskipTests"), ("test",))
    _SEED_ACQUISITION_SECONDS = 1200
    _failed_seed_keys: Set[str] = set()   # per process: a key whose seeding failed or was incomplete is not retried by this process

    def _seed_goal_argv(self, goals: Sequence[str]) -> List[str]:
        return (self._surefire_acquisition_goals(list(goals)) or list(goals)) if "test" in goals and "package" not in goals else list(goals)

    def _maven_seed(self) -> Optional[str]:
        """SO-1R (MAVEN-DEPENDENCY-SEED-002, kriya/tools/dependency_cache.py): the SEALED dependency seed of the committed base this validator's
        Maven execution belongs to, building it on first use; None (the private head then starts empty and the gate acquires for itself exactly as
        before) when the execution is not isolating, there is no committed base to derive it from, or seeding failed or was incomplete. The seed
        origin is ``seed_origin_workspace`` when the component that made a git-less execution copy declared it (the authority run, the candidate
        promotion), else the canonical workspace of this validator's origin. Keyed by the committed TREE, the toolchain/image identity, the seed
        goal sets, the registry authority and the protected upstream binding - never by a path or a process. Seeding never decides a verdict."""
        from kriya.control.run_coordinator import candidate_workspace_root
        from kriya.repository.snapshot import committed_head, committed_path_exists

        identity, decision = self.toolchain_identity, self.external_execution()
        if not self.dependency_seed_allowed or identity is None or not decision.contained or decision.refusal() is not None or not backend_provides_isolation(decision.backend()):
            return None
        origin = self.seed_origin_workspace or self.original_workspace_path or self._origin_root()
        canonical = os.path.realpath(candidate_workspace_root(origin) or origin)
        try:
            committed = committed_head(canonical)
            protected = load_protected_artifacts(canonical)
        except (OSError, ContainmentSetupError):
            return None   # no committed base to derive a seed from, or an invalid binding the gate itself refuses, typed
        if committed is None:
            return None
        commit, tree = committed
        # SO-1R GREENFIELD (owner ruling 4, 2026-12-04; kriya/tools/dependency_cache.py): a committed base with no root pom.xml (Kriya's empty greenfield
        # bootstrap) has nothing to seed from for the whole run; the seed then derives from the build definition of the tree this gate verifies, keyed by
        # its exact bytes. A committed base WITH a root pom.xml keeps the committed-tree seed and its key byte for byte (no existing seed goes stale).
        build_definition: Optional[Dict[str, Optional[str]]] = None
        if not committed_path_exists(canonical, commit, "pom.xml"):
            build_definition = maven_build_definition(self.workspace_path)
            if build_definition is None:
                return None   # no Maven build definition in the tree either: nothing to seed, nothing recorded as failed
        material: Dict[str, Any] = {
            "schema": SEED_SCHEMA, "tree": tree, "toolchain": [identity.language, identity.runtime, identity.runtime_version,
                                                               identity.containment_image, identity.image_digest],
            "goal_sets": [list(goals) for goals in self._SEED_GOAL_SETS],
            "registry": compute_authority_id(tuple(self.autonomy_cfg.acquisition_registry_hosts), self.autonomy_cfg.acquisition_registry_mirror),
            "protected": binding_identity(protected),
        }
        if build_definition is not None:
            material["build_definition"] = {"recipe": GREENFIELD_BUILD_DEFINITION_RECIPE, "files": build_definition}
        key = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
        state_root = self._state_root()
        seed = sealed_seed(state_root, key)
        if seed is not None:
            return seed
        if key in PolymorphicValidator._failed_seed_keys:
            return None
        sweep_legacy_seeds(state_root)
        return self._build_seed(state_root, key, canonical=canonical, commit=commit, tree=tree, identity=identity, protected=protected,
                                build_definition=build_definition, definition_root=self.workspace_path)

    def _build_seed(self, state_root: str, key: str, *, canonical: str, commit: str, tree: str, identity: Any, protected: Sequence[Any],
                    build_definition: Optional[Dict[str, Optional[str]]] = None, definition_root: Optional[str] = None) -> Optional[str]:
        """One contained registry-scoped acquisition per goal set over an EXPORT of ``commit``'s tracked tree (never the work tree), then an OFFLINE
        completeness probe of every goal set judged by the missing-dependency classification (an expected non-zero test exit is not a missing
        artifact: MEASURED, commons-lang 1880038c's zero-test selector exits 1 after everything resolved); a goal set still missing an artifact gets
        one more acquisition and probe. A goal set still missing an artifact is excluded (recorded); sealed when at least one goal set is complete,
        otherwise SEED_INCOMPLETE - recorded, never consumed, the gates acquire for themselves. Every attempt leaves a durable record (``record_seed_attempt``)."""
        from kriya.repository.snapshot import export_committed_tree

        started = time.monotonic()
        record: Dict[str, Any] = {"canonical_workspace": canonical, "commit": commit, "tree": tree, "acquisitions": [], "probes": [],
                                  "outcome": None, "reason": None,
                                  "source": "committed_tree" if build_definition is None else "build_definition"}
        if build_definition is not None:
            record["build_definition"] = dict(sorted(build_definition.items()))
        staging = staging_directory(state_root)
        published: Optional[str] = None
        try:
            export = os.path.join(staging, "workspace")
            os.mkdir(export, 0o700)
            if build_definition is None:
                export_committed_tree(canonical, commit, export)
            else:   # SO-1R GREENFIELD: only the keyed build-definition bytes (proven) and Kriya's placeholder test classes - never candidate source
                export_build_definition(definition_root or self.workspace_path, build_definition, export)
            def validator_factory(root: str) -> "PolymorphicValidator":
                # SO-1R GREENFIELD: the seeder acts for the gate that asked for the seed and carries exactly that gate's toolchain-declaration
                # authority (never more). MEASURED (real container): without it a greenfield build-definition export - the candidate's own pom.xml over an
                # empty committed base - was refused TOOLCHAIN_REQUIREMENT_CONFLICT and the seed stayed UNAVAILABLE although the gate itself was admitted.
                return PolymorphicValidator(root, original_workspace_path=canonical, autonomy_cfg=self.autonomy_cfg,
                                            toolchain_declaration_mutable=self._toolchain_declaration_mutable)

            seeder = validator_factory(export)
            seeder.dependency_seed_allowed = False
            seeder.toolchain_identity = identity
            seeder.declare_execution_copy(export)   # D2 S3 (creator provenance): THIS function made the git-less export, so it declares it
            with seeder.verification_session("dependency_seed"):
                cache = seeder._maven_cache_dir()

                def run(goals: Sequence[str], acquire: bool) -> Dict[str, Any]:
                    argv = maven_verification_argv(["mvn", "-B"] + ([] if acquire else ["-o"]) + [f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}"] + list(goals))
                    result = seeder._run_cmd_with_timeout(
                        argv, cwd=export, timeout=self._SEED_ACQUISITION_SECONDS, network=NetworkAuthority.DEPENDENCY_REGISTRY_ONLY if acquire
                        else NetworkAuthority.DENIED, acquisition=acquire, dependency_cache_path=cache, dependency_cache_writable=True, workspace_path=export)
                    missing = (not acquire and result.get("returncode") != 0
                               and classify_maven_offline_failure_text(result.get("stdout", "") + result.get("stderr", "")) == OfflineFailureKind.MISSING_DEPENDENCY)
                    record["acquisitions" if acquire else "probes"].append({
                        "goals": list(goals), "exit": result.get("returncode"), "timeout": bool(result.get("timeout")),
                        "target_started": result.get("target_started"), **({} if acquire else {"missing_dependency": missing})})
                    if result.get("target_started") is False or result.get("timeout"):
                        raise SeedIntegrityError(f"mvn {' '.join(goals)} {'timed out' if result.get('timeout') else 'did not start'}")
                    return {"missing": missing, "output": result.get("stdout", "") + result.get("stderr", ""), "returncode": result.get("returncode")}

                incomplete = []
                window_start = time.time()
                initial = [run(self._seed_goal_argv(goals), acquire=True) for goals in self._SEED_GOAL_SETS]
                # ADAPTIVE-DEPENDENCY-CLOSURE-001: the records the initial acquisitions left, before any offline probe; a goal set whose probe still lacks a
                # coordinate these records PROVE absent from the approved registries is excluded at once - a second acquisition of it cannot succeed.
                initial_records = snapshot_maven_resolver_records(cache, window_start=window_start, window_end=time.time())
                hosts = list(self.autonomy_cfg.acquisition_registry_hosts)
                for goals, acquired in zip(self._SEED_GOAL_SETS, initial, strict=True):
                    probe = run(self._seed_goal_argv(goals), acquire=False)
                    if probe["missing"]:
                        absence = maven_absence_verdict(initial_records, {"invoked": True, "timeout": False, "returncode": acquired["returncode"]},
                                                        probe["output"], approved_hosts=hosts,
                                                        model_text_untrustworthy=maven_model_text_assessment(export).text_untrustworthy)
                        if absence["verdict"] == ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES:
                            record.setdefault("absent_from_approved_registries", []).append(absence["coordinate"])
                            incomplete.append(" ".join(goals))
                            continue
                        run(self._seed_goal_argv(goals), acquire=True)
                        if run(self._seed_goal_argv(goals), acquire=False)["missing"]:
                            incomplete.append(" ".join(goals))
                # Each goal set stands alone (MEASURED, commons-text 5076f720 consuming the protected commons-lang3 candidate: `package` runs
                # cyclonedx makeAggregateBom, which writes resolver-status.properties into the READ-ONLY protected GAV directory and aborts, so that
                # goal set can never complete there while `test` does). A goal set still missing an artifact is EXCLUDED and recorded: a gate running
                # it finds its artifacts missing offline and acquires for itself exactly as before. Nothing complete at all: SEED_INCOMPLETE.
                record["excluded_goal_sets"] = incomplete
                if len(incomplete) == len(self._SEED_GOAL_SETS):
                    raise SeedIntegrityError(f"SEED_INCOMPLETE: still missing an artifact offline after two acquisitions for {incomplete}")
                shutil.copytree(cache, os.path.join(staging, SEED_REPOSITORY), symlinks=True)
            shutil.rmtree(export, ignore_errors=True)
            record["seconds"] = round(time.monotonic() - started, 1)
            published = seal_seed(staging, state_root=state_root, key=key, protected_relpaths=[a.repository_relpath for a in protected],
                                  provenance={k: record[k] for k in ("commit", "tree", "acquisitions", "probes", "seconds", "excluded_goal_sets", "source",
                                                                     *(("build_definition",) if build_definition is not None else ()))})
            record["outcome"] = "SEALED"
        except Exception as error:  # an optimization: any failure leaves every gate exactly as it was (its own acquisition), recorded durably
            record["outcome"], record["reason"] = "UNAVAILABLE", f"{type(error).__name__}: {error}"
            discard_staging(staging)
            PolymorphicValidator._failed_seed_keys.add(key)
        record["seconds"] = round(time.monotonic() - started, 1)
        evidence = record_seed_attempt(state_root, key, record)
        if published is None:
            logger.warning("MAVEN_DEPENDENCY_SEED_UNAVAILABLE %s at %s after %.1fs: %s (evidence %s) - every gate acquires for itself as before",
                           canonical, commit[:12], record["seconds"], record["reason"], evidence)
            return None
        logger.info("MAVEN_DEPENDENCY_SEED_SEALED %s at %s (tree %s) in %.1fs: acquisitions %s, offline probes %s; every Maven head starts from a "
                    "verified copy (evidence %s)", canonical, commit[:12], tree[:12], record["seconds"],
                    [a["exit"] for a in record["acquisitions"]], [p["exit"] for p in record["probes"]], evidence)
        return published

    def _protected_artifact_mounts(self, dependency_cache_path: Optional[str], backend: Any) -> Tuple[MountSpec, ...]:
        """MR-2 (kriya/tools/protected_artifacts.py): the READ-ONLY mounts of the upstream candidate artifacts bound to this validator's origin
        workspace, nested at their GAV directories inside the Maven local repository this command mounts. Nothing when no binding exists. A binding
        with a non-isolating backend, or with a dependency directory that is not this scope's Maven repository (Gradle has no such layout here),
        is a typed refusal: the command never runs without the bound bytes."""
        # The binding belongs to the WORKSPACE this validator acts for, not to the tree it executes in: MR prepare runs every gate in a plan
        # sandbox (gate_orchestrator: PolymorphicValidator(worktree, original_workspace_path=workspace)) and an authority / acceptance oracle in a
        # declared execution copy; keyed by _origin_root() both found no binding and resolved the GAV without the bound bytes (MEASURED 2026-11-25).
        # MR-2 run 6: a unit of an enforce run executes in the run's plan worktree (<root>/.kriya/worktree), so that worktree is its gates'
        # "original" workspace; the run coordinator's lease names the canonical workspace it is a candidate of (candidate_workspace_root:
        # authoritative, never inferred from a path), which holds the binding. Anything the active run did not authorize stays itself.
        from kriya.control.run_coordinator import candidate_workspace_root

        base = self.original_workspace_path or self._origin_root()
        artifacts = load_protected_artifacts(candidate_workspace_root(base) or base)
        if not artifacts or dependency_cache_path is None:
            return ()
        if not backend_provides_isolation(backend):
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_REQUIRES_ISOLATION,
                                         "protected upstream artifacts can only be bound read-only by an isolating containment backend")
        if (self._gate_caches or {}).get("maven") != dependency_cache_path:
            raise ProtectedArtifactError(PROTECTED_ARTIFACT_TOOL_UNSUPPORTED,
                                         f"protected upstream artifacts are bound to a Maven local repository; {dependency_cache_path!r} is not this scope's")
        self._protected_in_use, self._protected_cache_host = artifacts, os.path.abspath(dependency_cache_path)
        return protected_mounts(artifacts, cache_host=self._protected_cache_host, cache_mount=MAVEN_CACHE_MOUNT)

    def _is_gate_view_root(self, mounted_workspace: str) -> bool:
        return self._gate_view is not None and os.path.realpath(mounted_workspace) == os.path.realpath(self._gate_view.root)

    @staticmethod
    def _prepare_mount_directory(root: str, relpath: str) -> None:
        """A mount TARGET inside a tree Kriya owns, created by Kriya (this user, 0700) before the container starts: the daemon would otherwise create
        it as its own user, and a read-only workspace could not be given one at all."""
        current = root
        for part in relpath.split("/"):
            current = os.path.join(current, part)
            try:
                os.mkdir(current, 0o700)
            except FileExistsError:
                pass

    def _prepare_git_metadata_target(self, mounted_workspace: str, git_metadata: Optional[Any]) -> None:
        """D2 S3: an export bound onto a workspace that has no `.git` needs a directory to be mounted on. Where the workspace is a tree Kriya
        created for this execution (a gate view, a tooling directory, an execution copy) Kriya creates that target itself; anywhere else - a
        canonical, original, candidate or authority-bearing tree - it never does: the daemon would put a `.git` into a tree whose repository
        identity is not Kriya's to change, so the run is refused, typed. A present `.git` (a gitfile, a directory) is handled by the backend's
        existing branches and creates nothing."""
        if git_metadata is None or os.path.lexists(os.path.join(mounted_workspace, ".git")):
            return
        if os.path.realpath(mounted_workspace) not in self._owned_trees:
            from kriya.tools.git_metadata import GIT_METADATA_TARGET_NOT_OWNED, GitMetadataError

            raise GitMetadataError(
                GIT_METADATA_TARGET_NOT_OWNED,
                f"{mounted_workspace!r} has no .git and is not a tree Kriya created for this execution; mounting the sanitized Git metadata "
                "would create a .git in it - refusing to start the container")
        self._prepare_mount_directory(mounted_workspace, ".git")

    def _venv_mounts(self, mounted_workspace: str, *, writable: bool) -> Tuple[MountSpec, ...]:
        """OI-142 under containment: the project venv outlives a gate's view (a venv created in a view would die with it) while the gate's workspace mount is the view, which holds no
        `.kriya/venv`. The venv's HOST source is the ephemeral unit the open verification scope allocated (``_venv_source``; PYTHON-VENV-SOURCE-REUSE-001) - never ``<origin>/.kriya/venv``, which
        no mount consults and a candidate may plant anything at. It is bound at the mount-relative path every contained command already uses (`.kriya/venv`): READ-ONLY for every gate, writable
        only for the two steps that create and populate it. Nothing when the mounted workspace is not the open view (the venv is then inside it) or the scope has built no venv yet; a source
        the scope holds that is missing or is not its own unit is a typed refusal, never an empty mount."""
        if not self._is_gate_view_root(mounted_workspace):
            return ()
        source = self._venv_source
        if source is None:
            return ()  # the scope has built no venv yet
        self._require_scope_owned_venv_source(source)
        self._prepare_mount_directory(self._gate_view.root, f"{KRIYA_DIRECTORY_NAME}/venv")
        return (MountSpec(host_path=source, container_path=VENV_CONTAINER_PATH, writable=writable),)

    def _allocate_venv_source(self) -> str:
        """A new host source for the project venv of this scope: an ephemeral unit that stays owned (and so its pathname taken) until the outermost scope ends. An ``OSError`` is the
        caller's (venv creation reports it as that attempt's error)."""
        source = create_ephemeral_cache(self._state_root(), "venv")
        self._venv_units += (source,)
        self._venv_source = source
        return source

    def _require_scope_owned_venv_source(self, source: str) -> None:
        """What is bound as the project venv is exactly the unit this scope allocated: missing is the environment's failure (PYTHON_ENVIRONMENT_UNAVAILABLE), anything that is there
        but is not that scope-owned ephemeral unit (a link, a file, another scope's unit) is the authority refusal PROJECT_VENV_SOURCE_NOT_SCOPE_OWNED. Never an empty mount."""
        if not os.path.lexists(source):
            raise ContainmentSetupError(
                f"{PYTHON_ENVIRONMENT_UNAVAILABLE}: the project venv source {source} of this verification scope no longer exists; nothing was executed, and no venv is recreated after the command was approved")
        if source not in self._venv_units or not is_ephemeral_cache(source):  # (is_ephemeral_cache is False for a link)
            raise DependencyCacheError(
                PROJECT_VENV_SOURCE_NOT_SCOPE_OWNED, f"{source} is not the ephemeral venv unit this verification scope allocated; it is never bound as the project venv")

    def _bound_git_metadata(self, mounted_workspace: str) -> Optional[Any]:
        """OD-1 (BACKEND-FINAL-CLOSURE-005): the sanitized Git metadata export
        the container sees as the workspace's ``.git`` (kriya/tools/
        git_metadata.py), bound to this validator's original workspace and
        the checkout's exact HEAD; None when ``autonomy.git_metadata_export``
        is off or the tree is not a git checkout (a non-git project, D2B's
        tooling-only directory). Resolved once per mounted tree; a stale or
        wrong-workspace export raises its typed GitMetadataError (a
        ContainmentSetupError: the gate refuses, never runs unverified)."""
        if not getattr(self.autonomy_cfg, "git_metadata_export", False):
            return None
        from kriya.tools.git_metadata import bound_git_metadata

        cache = self._git_metadata_mounts
        key = os.path.realpath(mounted_workspace)
        if key not in cache:
            state_root = self._state_root()
            cache[key] = bound_git_metadata(mounted_workspace=mounted_workspace,
                                            original_workspace=self.original_workspace_path,
                                            state_root=state_root, enabled=True)
        return cache[key]

    def _run_cmd_with_timeout(
        self, cmd: List[str], cwd: str, timeout: int = 300, stdin_payload: Optional[str] = None,
        network: NetworkAuthority = NetworkAuthority.DENIED,
        dependency_cache_path: Optional[str] = None, dependency_cache_writable: bool = False,
        acquisition: bool = False, workspace_path: Optional[str] = None, venv_writable: bool = False,
    ) -> Dict[str, Any]:
        cmd = maven_verification_argv(cmd)   # MAVEN-GATE-FORMATTER-APPLY-MODE-001: the one spawn point every validator Maven command passes (idempotent backstop)
        self.guard_command_against_view(cmd, cwd)
        self._audit_run_command(cmd, cwd)
        self._register_gate_output(cmd, cwd)
        profile, backend = self.build_containment_profile_and_backend(
            network=network, dependency_cache_path=dependency_cache_path,
            dependency_cache_writable=dependency_cache_writable, acquisition=acquisition,
            workspace_path=workspace_path, venv_writable=venv_writable,
        )
        if profile is None or backend is None:
            # S8 orphan removal (S8-ORPHAN-HOST-CODE-001): the validator's profile builder never returns a host (None, None) (tests/test_s8_host_branches_are_gone.py), so no project-controlled
            # command is ever spawned on the host from here; a missing profile or backend is the typed refusal, never a bare spawn.
            raise ContainmentSetupError(
                f"no containment profile/backend for {cmd[:1]!r}: project-controlled execution has no host mode and is refused, never run uncontained")
        launched = time.monotonic()
        protected, self._protected_in_use = self._protected_in_use, ()
        protected_cache_host, self._protected_cache_host = self._protected_cache_host, None
        result = ProcessController().run(
            cmd, cwd=cwd, timeout=timeout, stdin_payload=stdin_payload,
            containment_profile=profile, containment_backend=backend,
        )
        recovery = self._bind_source_relaunch_record(result)
        if recovery is not None:
            # BIND-SOURCE-RELAUNCH-001 (owner ruling 2026-11-11): the backend refused to start the container for a bind source that EXISTS on the host (the typed
            # fact kriya/tools/containment.py established; nothing is re-read from text here). Nothing about the candidate was observed, so the SAME launch - this
            # command, cwd, stdin, profile and backend, unchanged - is made ONCE more. The bound is what remains of this launch's own timeout: no deadline, run clock
            # or budget is reset, no model is called and no byte of the candidate changes in between. A second identical refusal is returned as it is (the typed
            # never-started result the gates stop on); nothing else is ever relaunched.
            remaining = max(1, int(timeout - (time.monotonic() - launched)))
            logger.warning("%s: relaunching the same contained command once (%s; %ss of its timeout left)", recovery["reason_code"], cmd[:1], remaining)
            result = ProcessController().run(
                cmd, cwd=cwd, timeout=remaining, stdin_payload=stdin_payload,
                containment_profile=profile, containment_backend=backend,
            )
            again = result.infrastructure_diagnostic or {}
            recovery["relaunch_outcome"] = ("SAME_CONDITION" if again.get("reason_code") == BACKEND_BIND_SOURCE_MISSING_BUT_PRESENT_ON_HOST
                                            else "TARGET_STARTED" if result.target_started else "TARGET_NOT_STARTED")
            recovery["relaunch_returncode"], recovery["relaunch_timeout_seconds"] = result.returncode, remaining
            logger.warning("%s: the relaunch ended %s", recovery["reason_code"], recovery["relaunch_outcome"])
        if network is NetworkAuthority.DEPENDENCY_REGISTRY_ONLY:
            # SEC-006: raises RegistryAcquisitionSetupError (a
            # ContainmentSetupError) rather than returning if the
            # acquisition container's own trusted setup script
            # (firewall/IPv6/privilege-drop) failed - never let that
            # failure be misread as an ordinary mvn/pip result.
            finalize_registry_acquisition_result(result)
        launched_result = result.to_dict()
        if recovery is not None:
            launched_result["infrastructure_recovery"] = recovery
        if protected:
            # MR-2: the bound bytes are what the command (and its one relaunch) consumed; a store that changed meanwhile is a typed stop, never a result.
            verify_unchanged(protected)
            # MAVEN-PACKAGE-PROTECTED-GAV-001: and nothing beside them could have changed what resolves (only resolver bookkeeping may remain).
            verify_gav_directories(protected, cache_host=protected_cache_host or "")
            launched_result["protected_artifacts"] = binding_identity(protected)
        return launched_result

    def _bind_source_relaunch_record(self, result: Any) -> Optional[Dict[str, Any]]:
        """BIND-SOURCE-RELAUNCH-001: the record that authorizes ONE relaunch of the launch that just returned, or None. Only the exact typed condition qualifies
        (the backend's bind-source refusal of a source that exists on the host: a target that never started and did not time out); a source absent on the host, any
        other backend error and every started target do not. At most one per outermost verification scope (one gate execution, nested gates included); a launch
        outside any scope has its own single relaunch."""
        diagnostic = getattr(result, "infrastructure_diagnostic", None)
        if not isinstance(diagnostic, dict) or diagnostic.get("reason_code") != BACKEND_BIND_SOURCE_MISSING_BUT_PRESENT_ON_HOST:
            return None
        if self._cache_scope_depth > 0 and self._bind_source_recovery is not None:
            return None
        record: Dict[str, Any] = {"reason_code": BACKEND_BIND_SOURCE_MISSING_BUT_PRESENT_ON_HOST, "relaunches": 1, "first_launch": dict(diagnostic),
                                  "first_launch_returncode": getattr(result, "returncode", None)}
        if self._cache_scope_depth > 0:
            self._bind_source_recovery = record
        return record

    def _register_gate_output(self, cmd: List[str], cwd: str) -> None:
        """FILE-INTEGRITY-CONTRACT-001B: the verification gate now running
        designates the output roots of the exact toolchain command it is
        about to run (gate_output_roots); nothing else it creates is
        accepted."""
        binding, gate, view = self.tree_binding, self._gate, self._gate_view
        if gate is None:
            return
        if view is not None:  # the toolchain writes into the view: its output roots are relative to the view
            for root in gate_output_roots(cmd, cwd):
                relative = os.path.relpath(root if os.path.isabs(root) else os.path.join(cwd, root), view.root)  # a relative root (`javac -d build`) is the command's cwd's
                if not relative.startswith(".."):
                    view.output_roots.add(relative)
            return
        if binding is None:
            return
        for root in gate_output_roots(cmd, cwd):
            binding.authorize_gate_output(gate, os.path.relpath(root, binding.root))

    def _dependency_cache_dir(self, tool: str) -> str:
        """R3: the EPHEMERAL dependency directory of ``tool`` (``maven``: the local repository; ``gradle``: the Gradle user home -
        GRADLE-WRAPPER-CONTAINMENT-001) for the verification scope now open: empty when first asked for, shared by that scope's offline execution
        and registry-scoped acquisition, removed with the scope (kriya/tools/dependency_cache.py). There is no persistent per-workspace cache: a
        persistent writable one let a candidate rewrite the bytes a later gate trusts. Outside a scope there is none to give: a typed refusal."""
        if self._gate_caches is None:
            raise DependencyCacheError(
                DEPENDENCY_CACHE_SCOPE_REQUIRED,
                f"a {tool} dependency directory was asked for outside a verification scope (a gate, a verification session or an authority run)")
        if tool not in self._gate_caches:
            # SO-1R: a Maven head starts from a byte-verified copy of the committed base's sealed seed (built here on first use); seeding happens
            # BEFORE the head exists, so the seeder's own scope never sees a half-made head of this one.
            seed = self._maven_seed() if tool == "maven" else None
            try:
                head = create_ephemeral_cache(self._state_root(), tool)
            except OSError as error:
                raise DependencyCacheError(DEPENDENCY_CACHE_SCOPE_REQUIRED, f"no ephemeral {tool} dependency directory could be created: {error}") from error
            self._gate_caches[tool] = head
            if seed is not None:
                try:
                    copied = populate_from_seed(seed, head)
                except (SeedIntegrityError, OSError) as error:
                    # Fail closed: a seed that is not byte-for-byte what was sealed is never consumed, and this scope does not run on it.
                    raise DependencyCacheError(DEPENDENCY_SEED_INTEGRITY_FAILED, f"the sealed dependency seed {os.path.basename(seed)[:16]} "
                                               f"failed verification ({error}); nothing ran") from error
                self.dependency_seed_in_use = {"seed": os.path.basename(seed), "files": copied}
        return self._gate_caches[tool]

    def _maven_cache_dir(self) -> str:
        """R3: the Maven local repository of the verification scope now open (SEC-001-P6 Stage 2: outside every source tree, under the Kriya state
        root, so a project build that walks the tree - Apache RAT, NoHttp checkstyle - never meets cached artifacts). It is ephemeral, see
        ``_dependency_cache_dir``; an in-tree ``.kriya/m2_cache`` an earlier Kriya left is not read and not moved."""
        return self._dependency_cache_dir("maven")

    @staticmethod
    def _validation_result(success: bool, output: str, command_result: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Keep attested contained-toolchain evidence with the gate verdict.
        GRADLE-WRAPPER-CONTAINMENT-001: a typed ``environment_reason_code``
        (the verification tool could not start) and the distribution
        provenance travel with the verdict, so the gate is classified from a
        structured code, never from the tool's text."""
        result: Dict[str, Any] = {"success": success, "output": output}
        result.update(execution_evidence(command_result))
        if isinstance(command_result, dict):
            for key in ("environment_reason_code", "gradle_distribution"):
                if command_result.get(key) is not None:
                    result[key] = command_result[key]
            if command_result.get("acquisition_incomplete") is True:
                result["acquisition_incomplete"] = True  # JVM-TEST-PHASE-001: typed transport of the acquisition-incomplete marker
            if isinstance(command_result.get("dependency_absence"), dict):
                # ADAPTIVE-DEPENDENCY-CLOSURE-001: the acquisition owner's typed absence verdict travels beside the (unchanged) no-verdict code; only the
                # gate orchestrator's ownership decision may turn it into a candidate failure.
                result["dependency_absence"] = command_result["dependency_absence"]
            diagnostic = command_result.get("infrastructure_diagnostic")
            if result.get("environment_reason_code") is None and command_result.get("target_started") is False:
                # R-13 (VERIFICATION-ENVIRONMENT-VERDICT): the verification tool NEVER STARTED - the containment owner's typed fact, not an exit status and not text. Nothing
                # about the candidate was observed, whatever the backend's reason, so this is an environment verdict for EVERY gate that builds its result here: the typed
                # code makes each consumer of ``environment_reason_code`` stop as the existing verification_infrastructure_failure - never a compile / test failure of the
                # candidate, never charged to it, never offered to the Developer for repair. The code is the backend's own diagnostic when it has one (BIND-SOURCE-RELAUNCH-001:
                # still refused after the one relaunch, or a source absent on the host), else the generic never-started code. Before this, only the host-present bind-source
                # refusal was typed and every other refusal was returned as an ordinary failed gate (MEASURED: the Python compile gate reported COMPILATION FAILURE).
                known = isinstance(diagnostic, dict) and diagnostic.get("reason_code") in INFRASTRUCTURE_DIAGNOSTIC_CODES
                result["success"] = False
                result["environment_reason_code"] = diagnostic["reason_code"] if known else BACKEND_TARGET_NOT_STARTED
                note = (infrastructure_diagnostic_line(diagnostic) if known else
                        f"{BACKEND_TARGET_NOT_STARTED}: the contained verification tool did not start; nothing about the candidate was observed")
                result["output"] = f"{note}\n{output}"
        return result

    _MAVEN_ACQUISITION_INCOMPLETE_MARKER = "MAVEN_ACQUISITION_INCOMPLETE:"

    def _run_gradle_cmd(self, gradle_cmd: str, tasks: List[str], cwd: str, timeout: int = 600,
                        deadline: Optional[float] = None) -> Dict[str, Any]:
        """GRADLE-WRAPPER-CONTAINMENT-001: Gradle's counterpart of
        _run_maven_cmd. Host mode: byte-for-byte pass-through. Contained
        mode, in the owner-decided order: (1) the Kriya-managed Gradle user
        home for this workspace is mounted at GRADLE_CACHE_MOUNT; (2) the
        project's declared wrapper distribution is seeded from the host
        user's cache when its identity verifies (seed_gradle_distribution_
        from_host, provenance kept on the result); (3) one offline run
        (``--offline``, network DENIED); on a missing-dependency signature
        - the wrapper's distribution, a plugin or a dependency - ONE bounded
        registry-scoped acquisition running the same tasks (network
        DEPENDENCY_REGISTRY_ONLY, never unrestricted, result discarded);
        (4) one more offline run. A wrapper that still cannot start after
        that is an environment outcome (``environment_reason_code``
        GRADLE_DISTRIBUTION_UNAVAILABLE), never a compilation failure; a
        dependency still missing is the GRADLE_ACQUISITION_INCOMPLETE
        marker, as for Maven. ``--no-daemon`` in every phase: no daemon JVM
        outlives its container or holds the cache across attempts."""
        from kriya.tools.containment_oci import GRADLE_CACHE_MOUNT
        from kriya.tools.dependency_execution import (
            GRADLE_ACQUISITION_INCOMPLETE_MARKER,
            GRADLE_DISTRIBUTION_UNAVAILABLE,
            GRADLE_INVOCATION_FAILED,
            classify_gradle_offline_failure_text,
            gradle_wrapper_start_failed,
            seed_gradle_distribution_from_host,
        )

        cache_dir = self._dependency_cache_dir("gradle")
        provenance = seed_gradle_distribution_from_host(self.workspace_path, cache_dir)
        logger.info("Gradle distribution seed (%s): %s", provenance.get("status"), provenance.get("url", "-"))
        common = ["--no-daemon", "--console=plain"]
        desc = f"{gradle_cmd} {' '.join(tasks)}"

        def _bounded(seconds: int) -> int:
            if deadline is None:
                return seconds
            return max(1, min(seconds, int(deadline - time.monotonic())))

        def _deadline_exhausted() -> bool:
            return deadline is not None and time.monotonic() >= deadline

        def _offline_attempt() -> Dict[str, Any]:
            result = self._run_cmd_with_timeout(
                [gradle_cmd, "--offline", *common, *tasks], cwd=cwd, timeout=_bounded(timeout),
                network=NetworkAuthority.DENIED, dependency_cache_path=cache_dir, dependency_cache_writable=True,
            )
            result["gradle_distribution"] = provenance
            result["gradle_user_home"] = GRADLE_CACHE_MOUNT
            return result

        def _acquire() -> Dict[str, Any]:
            argv = [gradle_cmd, *common, *tasks]
            try:
                result = self._run_cmd_with_timeout(
                    argv, cwd=cwd, timeout=_bounded(timeout),
                    network=NetworkAuthority.DEPENDENCY_REGISTRY_ONLY, acquisition=True,
                    dependency_cache_path=cache_dir, dependency_cache_writable=True,
                )
            except ContainmentSetupError:
                raise  # SEC-006: a containment-setup failure is never an ordinary acquisition outcome
            except Exception as error:
                logger.warning(f"Gradle acquisition ({desc!r}) failed to invoke: {error}")
                return acquisition_evidence(argv, None, reason=f"failed to invoke: {type(error).__name__}: {error}")
            log_acquisition_outcome("gradle", desc, returncode=result["returncode"], timed_out=result.get("timeout", False))
            # GRADLE-ACQUISITION-EVIDENCE-001: the phase's record travels with the offline result, never as its verdict.
            return acquisition_evidence(argv, result)

        def _environment(result: Dict[str, Any], code: str, why: str) -> Dict[str, Any]:
            marked = dict(result)
            marked["environment_reason_code"] = code
            marked["stderr"] = f"{code}: {why}\n{result.get('stderr', '')}"
            return marked

        def _never_started(result: Dict[str, Any]) -> Dict[str, Any]:
            note = infrastructure_diagnostic_line(result.get("infrastructure_diagnostic"))
            return _environment(result, GRADLE_INVOCATION_FAILED,
                                f"the contained {gradle_cmd} did not start - the verification tool never ran, nothing about the candidate was observed" + (f" ({note})" if note else ""))

        first = _offline_attempt()
        if first["returncode"] == 0:
            return first
        if first.get("target_started") is False:  # a launcher that never started has nothing to acquire for and no verdict to give
            return _never_started(first)
        first_output = first.get("stdout", "") + first.get("stderr", "")
        if classify_gradle_offline_failure_text(first_output) != OfflineFailureKind.MISSING_DEPENDENCY:
            return first
        if _deadline_exhausted():
            if gradle_wrapper_start_failed(first_output):
                return _environment(first, GRADLE_DISTRIBUTION_UNAVAILABLE,
                                    "the Gradle wrapper could not obtain its distribution and the run's generation "
                                    "deadline left no time to acquire it - the verification tool never started")
            return self._gradle_acquisition_incomplete(first, tasks, "the run's generation deadline left no time to acquire it")
        logger.info("%s failed offline with a missing-dependency/distribution signature - running ONE bounded "
                    "registry-scoped acquisition, then one more offline attempt.", desc)
        acquired = _acquire()
        if _deadline_exhausted():
            if gradle_wrapper_start_failed(first_output):
                return with_acquisition_evidence(_environment(
                    first, GRADLE_DISTRIBUTION_UNAVAILABLE,
                    "the Gradle wrapper could not obtain its distribution and the run's generation "
                    "deadline ran out during acquisition - the verification tool never started"), acquired)
            return with_acquisition_evidence(self._gradle_acquisition_incomplete(
                first, tasks, "the run's generation deadline ran out during acquisition"), acquired)
        second = with_acquisition_evidence(_offline_attempt(), acquired)
        if second["returncode"] == 0:
            logger.info(f"Acquisition (gradle, {desc!r}): authoritative offline retry followed and succeeded.")
            return second
        if second.get("target_started") is False:
            return _never_started(second)
        second_output = second.get("stdout", "") + second.get("stderr", "")
        if gradle_wrapper_start_failed(second_output):
            return _environment(
                second, GRADLE_DISTRIBUTION_UNAVAILABLE,
                f"the Gradle wrapper could not obtain its distribution ({provenance.get('url', 'undeclared')}; host seed "
                f"{provenance.get('status')}) after one bounded registry-scoped acquisition - the verification tool "
                "never started, nothing about the candidate was observed",
            )
        if classify_gradle_offline_failure_text(second_output) != OfflineFailureKind.MISSING_DEPENDENCY:
            return second
        return self._gradle_acquisition_incomplete(
            second, tasks, "it is still missing after one bounded, registry-scoped reacquisition attempt",
            marker=GRADLE_ACQUISITION_INCOMPLETE_MARKER)

    def _gradle_acquisition_incomplete(self, result: Dict[str, Any], tasks: List[str], why: str, *,
                                       marker: str = "GRADLE_ACQUISITION_INCOMPLETE:") -> Dict[str, Any]:
        marked = dict(result)
        marked["acquisition_incomplete"] = True  # JVM-TEST-PHASE-001: the typed transport of this fact (see _acquisition_incomplete)
        marked["stderr"] = (
            f"{marker} offline execution for tasks {tasks!r} reports a missing dependency/plugin/distribution: {why} - "
            f"this is a dependency-acquisition gap, not necessarily a defect in the generated code.\n{result.get('stderr', '')}"
        )
        return marked

    def _run_maven_cmd(self, goals: List[str], cwd: str, timeout: int = 300, stdin_payload: Optional[str] = None,
                       deadline: Optional[float] = None, tooling_only: bool = False, offline_only: bool = False,
                       workspace_path: Optional[str] = None) -> Dict[str, Any]:
        """The `contained_execution_required`-aware replacement for a
        direct `_run_cmd_with_timeout(["mvn"] + goals, ...)` call - SEC-001
        live-validation follow-up (2026-09-11): the ORIGINAL version of
        this method warmed the cache via a single, fixed `dependency:
        go-offline` call - a real live run found this insufficient:
        `dependency:go-offline` resolves declared `<dependencies>` but
        does NOT reliably resolve build-LIFECYCLE PLUGIN artifacts
        (confirmed live - `maven-resources-plugin`, a DEFAULT lifecycle
        plugin the goal never even declared, and `maven-surefire-plugin`,
        both failed the identical way `dependency:go-offline` had
        supposedly already run for). Fixed by deriving acquisition from
        the REAL goal about to run, not a static goal/plugin list:
        whatever `mvn <goals>` actually needs - declared dependencies,
        transitive plugin dependencies, anything the real lifecycle
        resolves - gets cached, because acquisition runs THE SAME goals,
        just with network permitted, instead of a narrower proxy goal.

        Host mode: byte-for-byte pass-through, unchanged, no flags added.

        Contained mode: tries OFFLINE first (network=DENIED, whatever is
        already cached from a prior gate call in this same run). Only on
        a genuine `OfflineFailureKind.MISSING_DEPENDENCY` (not just any
        nonzero exit) does it run ONE bounded acquisition - `mvn <goals>`
        again, network=UNRESTRICTED, still fully filesystem/process-
        contained - then ONE more offline retry. The acquisition run's
        own result/side effects are always discarded (logged, never
        returned) - it is PREPARATION ONLY and must never be mistaken for
        compile/test/runtime PASS evidence; only an offline attempt's
        result is ever returned from this method. If the retry still
        shows materially identical missing-artifact evidence (compared
        via `maven_missing_artifact_signature`, falling back to "still
        MISSING_DEPENDENCY" if the specific coordinate can't be
        extracted from either message), this terminates deterministically
        - the retry's own result is returned with a distinguishing
        `MAVEN_ACQUISITION_INCOMPLETE:` marker prefixed onto stderr, so a
        caller can tell "acquisition could not complete" apart from an
        ordinary code-level test/compile failure - never a third
        acquisition, never a loop, never a fallback to unrestricted
        networking for the goals themselves.

        ``tooling_only`` (D2B, runtime verification): the acquisition never
        runs ``goals`` - for a runtime command those execute the candidate
        application, which must never hold registry network authority. It
        resolves only the Maven plugins the command names, through each
        plugin's inert ``help`` goal, in an empty Kriya-owned directory
        mounted as the container's workspace (no candidate POM, ``.mvn/``,
        sources or classes exist there), then the exact command runs offline
        once more. A command that names no plugin goal gets no acquisition.
        Compile and test keep the goal-derived acquisition above: those goals
        build and test candidate code by design, and their dependency set is
        not knowable without the project's own build.

        ``offline_only`` (MAVEN-SPOTLESS-FORMATTER-CORRECTION-001): exactly one offline attempt in the CURRENT scope's layer and its result, whatever it
        is - never an acquisition. ``workspace_path``: the tree the container mounts when ``cwd`` is a Kriya-owned copy, not this validator's tree."""
        # SO-1R: the scope's private head already starts from the committed base's verified seed copy (``_dependency_cache_dir``); what it lacks,
        # the one bounded acquisition below fetches into the head exactly as before. No chained repository, no extra mount.
        cache_dir = self._maven_cache_dir()
        return self._run_maven_cmd_in_scope(goals, cwd, cache_dir, timeout=timeout, stdin_payload=stdin_payload, deadline=deadline,
                                            tooling_only=tooling_only, offline_only=offline_only, workspace_path=workspace_path)

    def _run_maven_cmd_in_scope(self, goals: List[str], cwd: str, cache_dir: str, *, timeout: int, stdin_payload: Optional[str],
                                deadline: Optional[float], tooling_only: bool, offline_only: bool, workspace_path: Optional[str]) -> Dict[str, Any]:
        """``_run_maven_cmd``'s body over the scope's private writable head ``cache_dir``."""

        def _bounded(seconds: int) -> int:
            """``deadline`` (the run's root generation deadline, runtime
            verification): every step is capped by what remains of it."""
            if deadline is None:
                return seconds
            return max(1, min(seconds, int(deadline - time.monotonic())))

        def _offline_attempt() -> Dict[str, Any]:
            return self._run_cmd_with_timeout(
                maven_verification_argv(["mvn", "-B", "-o", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}"] + goals),
                cwd=cwd, timeout=_bounded(timeout), network=NetworkAuthority.DENIED,
                dependency_cache_path=cache_dir, dependency_cache_writable=True,
                **({"stdin_payload": stdin_payload} if stdin_payload is not None else {}),
                **({"workspace_path": workspace_path} if workspace_path is not None else {}),
            )

        def _deadline_exhausted() -> bool:
            return deadline is not None and time.monotonic() >= deadline

        goal_desc = f"mvn {' '.join(goals)}"
        # MAVEN-TEST-ACQUISITION-NO-TESTS-001: a supported Surefire ``test`` command is acquired by the same lifecycle with a selector that
        # matches every test class and no method (Surefire resolves its provider and forks, no test runs); every other command keeps the same
        # goals. Only the acquisition argv changes - ``_offline_attempt`` still runs the caller's exact ``goals``.
        surefire_prepared = None if tooling_only else self._surefire_acquisition_goals(goals)

        resolver_snapshot: Dict[str, Any] = {}

        def _acquire_for_this_goal() -> Dict[str, Any]:
            # ADAPTIVE-DEPENDENCY-CLOSURE-001: the acquisition's host-clock window, and the resolver records it left, taken BEFORE the offline retry runs
            # candidate code against the same writable layer (a record written later can never count as this acquisition's evidence).
            window_start = time.time()
            try:
                return _acquire_phase()
            finally:
                resolver_snapshot.update(snapshot_maven_resolver_records(cache_dir, window_start=window_start, window_end=time.time()))

        def _acquire_phase() -> Dict[str, Any]:
            if tooling_only:
                # R3 / owner decision (Option A): the runtime session's layer is fresh and ephemeral, so the project's own dependencies are resolved into IT
                # here (never inherited from a compile/test gate or a persistent cache): the named plugins first, then ``dependency:resolve`` of the project.
                tooling = self._acquire_maven_tooling(goals, cache_dir, _bounded(timeout))
                if _deadline_exhausted():  # the run's budget is gone: no second phase (the caller then reports the acquisition incomplete)
                    return tooling
                resolved = self._acquire_maven_project_dependencies(cwd, cache_dir, _bounded(max(timeout, self._RUNTIME_DEPENDENCY_ACQUISITION_SECONDS)))
                return {**tooling, "dependency_resolution": resolved}
            argv = maven_verification_argv(["mvn", "-B", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}"] + (surefire_prepared if surefire_prepared is not None else goals))
            # PREPARATION/ACQUISITION ONLY - network=DEPENDENCY_REGISTRY_ONLY
            # (SEC-006: registry-scoped, not unrestricted), same goals as
            # the authoritative offline run, result discarded. Never
            # contributes Quality Gate PASS evidence: the caller never sees
            # this call's own return value (OBS-005: its OUTCOME - exit
            # code/timeout/likely-resource-termination - is still always
            # recorded via _log_acquisition_outcome, just never its
            # content).
            try:
                result = self._run_cmd_with_timeout(
                    argv,
                    cwd=cwd, timeout=_bounded(timeout), network=NetworkAuthority.DEPENDENCY_REGISTRY_ONLY, acquisition=True,
                    dependency_cache_path=cache_dir, dependency_cache_writable=True,
                )
            except ContainmentSetupError:
                # SEC-006 (Invariant: containment/resource setup failure
                # must block execution, never degrade silently): a
                # RegistryAcquisitionSetupError (firewall/proxy/IPv6/
                # privilege-drop failure) must propagate as the distinct
                # containment-setup failure it is - NEVER get folded into
                # the generic "acquisition failed to invoke" warning below,
                # which would let a real security-mechanism failure look
                # like an ordinary, retryable missing-dependency outcome.
                raise
            except Exception as e:
                logger.warning(f"Maven acquisition (goal={goal_desc!r}) failed to invoke: {e}")
                return acquisition_evidence(argv, None, reason=f"failed to invoke: {type(e).__name__}: {e}")
            log_acquisition_outcome("maven", goal_desc, returncode=result["returncode"], timed_out=result.get("timeout", False))
            _log_acquisition_errors(goal_desc, result)
            # GRADLE-ACQUISITION-EVIDENCE-001: the phase's record travels with the offline result, never as its verdict.
            return acquisition_evidence(argv, result)

        def _judged(marked: Dict[str, Any], output: str) -> Dict[str, Any]:
            """ADAPTIVE-DEPENDENCY-CLOSURE-001: an acquisition-incomplete result plus, when the resolver records prove it, the typed absence verdict. The
            no-verdict marker is kept: the absence is evidence beside it, and only the gate orchestrator's ownership decision may act on it."""
            return self._with_dependency_absence(marked, resolver_snapshot, marked.get("acquisition_evidence"), output, cwd, cache_dir)

        first = _offline_attempt()
        if offline_only:
            return first
        if first["returncode"] == 0 or first.get("target_started") is False:  # a Maven that never started has nothing to acquire for
            return first
        first_output = first.get("stdout", "") + first.get("stderr", "")
        if classify_maven_offline_failure_text(first_output) != OfflineFailureKind.MISSING_DEPENDENCY:
            return first
        # Step-3 residuals (owner decision B-prime): the missing-dependency signature was read from Maven's TEXT. If a candidate field Maven echoes holds a line break (or the POM set cannot be
        # read), that text cannot be attributed to Maven, so it is not allowed to start a registry acquisition; the offline result is returned with its raw output untouched.
        unattributable = maven_model_text_assessment(cwd, goals=goals)
        if unattributable.withhold_acquisition:
            logger.info("mvn %s: the missing-dependency text is not attributable to Maven (%s); no acquisition.", " ".join(goals),
                        unattributable.contaminated or f"malformed POM(s): {', '.join(unattributable.malformed_poms)}")
            return first

        if _deadline_exhausted():
            return self._acquisition_incomplete(first, goals, "the run's generation deadline left no time to acquire it")
        if tooling_only and not self._maven_plugin_goals(goals):
            return self._acquisition_incomplete(
                first, goals, "the runtime command names no Maven plugin goal, and runtime verification never "
                "acquires by running candidate goals")
        logger.info(
            "mvn %s failed offline with a missing-dependency signature - running ONE bounded "
            "acquisition (network-enabled, preparation only, goals=%s) then one more offline "
            "attempt.", " ".join(goals), surefire_prepared if surefire_prepared is not None else goals,
        )
        acquired = _acquire_for_this_goal()
        if _deadline_exhausted():
            # Never a retry once the deadline is gone (it would be cut anyway).
            return with_acquisition_evidence(self._acquisition_incomplete(
                first, goals, "the run's generation deadline ran out during acquisition"), acquired)
        second = with_acquisition_evidence(_offline_attempt(), acquired)
        if second["returncode"] == 0:
            logger.info(f"Acquisition (maven, goal={goal_desc!r}): authoritative offline retry followed and succeeded.")
            return second
        logger.info(f"Acquisition (maven, goal={goal_desc!r}): authoritative offline retry followed but still failed.")
        second_output = second.get("stdout", "") + second.get("stderr", "")
        if classify_maven_offline_failure_text(second_output) != OfflineFailureKind.MISSING_DEPENDENCY:
            return second
        if isinstance(acquired, dict) and acquired.get("timeout") is True:
            # B1-RUN4-MAVEN-TEST-ACQUISITION-INCOMPLETE-001 (MEASURED, B1 run 4 s2): the acquisition was CUT SHORT by its bound and the retry still
            # lacks a dependency. The coordinate comparison below cannot apply: the first offline run (an empty layer) and the retry (a partly
            # filled one) name different coordinates by construction, and the unmarked retry reached the regression comparator as an ordinary
            # failure (REGRESSION_UNATTRIBUTED). What the cut-short acquisition never fetched is an acquisition gap, never candidate evidence.
            logger.warning("mvn %s still reports a missing dependency/plugin after its bounded acquisition timed out - acquisition-incomplete.",
                           " ".join(goals))
            return self._acquisition_incomplete(second, goals, "its one bounded, network-enabled acquisition timed out before fetching it")
        # ADAPTIVE-DEPENDENCY-CLOSURE-001: a COMPLETED acquisition whose retry still lacks a coordinate the resolver records prove absent from every approved
        # registry is that verdict, whichever branch below would have classified it (the empty-layer first run and the retry name different coordinates by
        # construction, so the "not materially identical" branch used to return it as an unmarked failure).
        judged = _judged(self._acquisition_incomplete(
            second, goals, "the coordinate it lacks does not exist in the approved registries"), second_output)
        if "dependency_absence" in judged:
            return judged
        if surefire_prepared is not None:
            # MAVEN-TEST-ACQUISITION-NO-TESTS-001: the coordinate comparison below assumes the acquisition ran the SAME goals as the retry. The
            # zero-test acquisition did not (no test executed), so a retry that still lacks anything - typically a Surefire provider the
            # selector did not make Maven resolve, a coordinate the empty-layer first run never reached - is an acquisition gap, never candidate
            # evidence for the regression comparator.
            logger.warning("mvn %s still reports a missing dependency/plugin after its zero-test acquisition - acquisition-incomplete.", " ".join(goals))
            return self._acquisition_incomplete(
                second, goals, "it is still missing after the one bounded, network-enabled acquisition (the Surefire zero-test preparation)")

        first_artifact = maven_missing_artifact_signature(first_output)
        second_artifact = maven_missing_artifact_signature(second_output)
        if first_artifact is not None and second_artifact is not None:
            # Both messages named a specific artifact/plugin coordinate -
            # compare them directly.
            materially_identical = first_artifact == second_artifact
        else:
            # Couldn't extract a specific coordinate from at least one
            # message - both are already confirmed MISSING_DEPENDENCY-
            # classified at this point, so treat that shared classification
            # as sufficient evidence of the same failure class rather than
            # attempting a third acquisition on an unclear signal.
            materially_identical = True
        if materially_identical:
            logger.warning(
                "mvn %s still reports a missing dependency/plugin after one bounded "
                "reacquisition - terminating deterministically as acquisition-incomplete, "
                "not retrying further.", " ".join(goals),
            )
            second = self._acquisition_incomplete(
                second, goals, "it is still missing after one bounded, network-enabled reacquisition attempt")
        return second

    # MAVEN-TEST-ACQUISITION-NO-TESTS-001 (MEASURED, one contained pair on Maven Resolver ef1d769, Surefire 3.6.0 / JUnit Platform, 2026-11-22):
    # the acquisition that RAN the whole suite online took 250.3 s; the same lifecycle with this selector took 129.8 s, reported
    # ``Tests run: 0`` for every module, wrote no test report, fetched surefire-junit-platform and junit-platform-launcher, and the unchanged
    # offline ``mvn -o test -fae`` that followed gave the identical module/test/failure evidence. The claim is exactly that: Surefire
    # executes no test. Other plugins bound to the lifecycle up to ``test`` still run during the acquisition (as they did before), and the
    # forked Surefire JVM still loads test classes for discovery.
    _SUREFIRE_ACQUISITION_SELECTOR = "-Dtest=*#kriyaAcquisitionNoSuchMethod"
    _SUREFIRE_ACQUISITION_FLAGS = (_SUREFIRE_ACQUISITION_SELECTOR, "-Dsurefire.failIfNoSpecifiedTests=false", "-DfailIfNoTests=false")
    _SUREFIRE_ACQUISITION_REPLACED_PROPERTIES = frozenset({"test", "surefire.failIfNoSpecifiedTests", "failIfNoTests"})

    @classmethod
    def _surefire_acquisition_goals(cls, goals: List[str]) -> Optional[List[str]]:
        """The acquisition-only goals of a SUPPORTED Surefire test command, or None (the acquisition then runs ``goals`` unchanged).

        Supported means: the one positional token is the lifecycle phase ``test`` (so neither Failsafe/integration-test nor packaging is
        reached), and every other token is an option shape the Maven test adapter produces - ``-fae``, ``-am``, ``-pl <modules>`` or a
        ``-Dkey=value`` property. Anything else (another phase or plugin goal, a profile, an unknown flag) is not inferred to be compatible.
        The caller's ``-Dtest`` selection and the two no-test failure switches are replaced by the zero-test selector in THIS invocation
        only; reactor, module and other property arguments are kept in order."""
        kept: List[str] = []
        phases: List[str] = []
        index = 0
        while index < len(goals):
            token = goals[index]
            if token == "-pl":
                if index + 1 >= len(goals) or goals[index + 1].startswith("-"):
                    return None
                kept += [token, goals[index + 1]]
                index += 2
                continue
            if token in ("-fae", "-am"):
                kept.append(token)
            elif token.startswith("-D") and "=" in token:
                if token[2:].split("=", 1)[0] not in cls._SUREFIRE_ACQUISITION_REPLACED_PROPERTIES:
                    kept.append(token)
            elif not token.startswith("-"):
                phases.append(token)
                kept.append(token)
            else:
                return None
            index += 1
        if phases != ["test"]:
            return None
        return kept + list(cls._SUREFIRE_ACQUISITION_FLAGS)

    @staticmethod
    def _maven_plugin_goals(goals: List[str]) -> List[str]:
        """The plugin invocations of a Maven command line (``prefix:goal`` or
        ``group:artifact[:version]:goal``); lifecycle phases and options excluded."""
        return [goal for goal in goals if not goal.startswith("-") and ":" in goal]

    def _declared_maven_plugin(self, prefix: str) -> Optional[str]:
        """``group:artifact[:version]`` of the plugin the project's own POM
        declares for ``prefix`` (Maven's naming: ``<prefix>-maven-plugin`` or
        ``maven-<prefix>-plugin``), read as XML - never by running Maven."""
        try:
            root = ET.parse(os.path.join(self.workspace_path, "pom.xml")).getroot()
        except (OSError, ET.ParseError):
            return None

        def local(element: ET.Element) -> str:
            return element.tag.rsplit("}", 1)[-1]  # namespace-agnostic tag name
        properties = {local(e): (e.text or "").strip() for p in root if local(p) == "properties" for e in p}
        for plugin in (e for e in root.iter() if local(e) == "plugin"):
            fields = {local(child): (child.text or "").strip() for child in plugin}
            if fields.get("artifactId") not in (f"{prefix}-maven-plugin", f"maven-{prefix}-plugin"):
                continue
            group = fields.get("groupId") or "org.apache.maven.plugins"
            version = re.sub(r"^\$\{([^}]+)\}$", lambda m: properties.get(m.group(1), ""), fields.get("version", ""))
            return f"{group}:{fields['artifactId']}" + (f":{version}" if version and "$" not in version else "")
        return None

    def format_bound_copy_offline(self, goals: List[str], authorized: Sequence[str], *, deadline: Optional[float] = None,
                                  timeout: int = 300) -> MavenFormatterCorrection:
        """MAVEN-SPOTLESS-FORMATTER-CORRECTION-001: run the project's own formatter ``goals`` (``mvn``, offline) on a Kriya-owned COPY of the bound tree, from
        INSIDE the gate that convicted - its view, its binding and its R3 dependency layer, which already holds the plugin the build's own check just ran.
        The view, the worktree and the binding are never written: the copy is proven against the binding (``copy_and_prove``), the whole copy is compared
        after the run (``formatter_tree_changes``), and only the formatted bytes of ``authorized`` files (the candidate's own) are returned. Never an
        acquisition, never a host process; a containment setup failure propagates. Anything else that is not exactly "only authorized files changed"
        is a typed refusal with nothing returned. The copy follows ``_acquire_maven_tooling``'s scratch unit (owned, under the state root, removed after)."""
        from kriya.repository.bound_tree import BoundTreeError, copy_and_prove
        from kriya.tools.dependency_execution import (
            MAVEN_FORMATTER_APPLIED,
            MAVEN_FORMATTER_COPY_UNPROVEN,
            MAVEN_FORMATTER_NO_CHANGE,
            MAVEN_FORMATTER_OFFLINE_UNAVAILABLE,
            MAVEN_FORMATTER_RUN_FAILED,
            MAVEN_FORMATTER_UNAUTHORIZED_CHANGE,
            MAVEN_FORMATTER_UNBOUND,
            formatter_tree_changes,
            maven_module_build_dirs,
            tree_file_identities,
        )

        view, binding = self._gate_view, self._gate_view_binding
        if self._gate is None or view is None or binding is None:
            return MavenFormatterCorrection(MAVEN_FORMATTER_UNBOUND, detail="no bound gate view is open: there is no proven tree to copy")
        manifest = binding.view_manifest()
        paths = {path for path, identity in manifest.items() if identity is not None} | set(binding.view_untracked())
        scratch = create_ephemeral_cache(self._state_root(), "formatter")
        self._owned_trees.add(scratch)  # Kriya created it and removes it below: containment may prepare a Git-metadata mount target in it
        try:
            try:
                copy_and_prove(self.workspace_path, scratch, paths, {path: manifest[path] for path in paths if path in manifest}, manifest_given=True)
            except BoundTreeError as error:
                return MavenFormatterCorrection(MAVEN_FORMATTER_COPY_UNPROVEN, detail=str(error)[:500])
            creation_roots = maven_module_build_dirs(scratch)
            before = tree_file_identities(scratch)
            result = self._run_maven_cmd(goals, cwd=scratch, timeout=timeout, deadline=deadline, offline_only=True, workspace_path=scratch)
            if (not isinstance(result, dict) or not isinstance(result.get("returncode"), int) or result.get("target_started") is False
                    or result.get("timeout") or result.get("timed_out")):
                return MavenFormatterCorrection(MAVEN_FORMATTER_RUN_FAILED, returncode=(result or {}).get("returncode") if isinstance(result, dict) else None,
                                                detail="the formatter did not run to an exit status")
            output = f"{result.get('stdout', '')}\n{result.get('stderr', '')}"
            if result["returncode"] != 0:
                missing = classify_maven_offline_failure_text(output) == OfflineFailureKind.MISSING_DEPENDENCY
                return MavenFormatterCorrection(MAVEN_FORMATTER_OFFLINE_UNAVAILABLE if missing else MAVEN_FORMATTER_RUN_FAILED,
                                                returncode=result["returncode"], detail=output[-2000:])
            changed, violations = formatter_tree_changes(before, tree_file_identities(scratch), authorized, creation_roots)
            if violations:
                return MavenFormatterCorrection(MAVEN_FORMATTER_UNAUTHORIZED_CHANGE, violations=violations[:50], returncode=0)
            if not changed:
                return MavenFormatterCorrection(MAVEN_FORMATTER_NO_CHANGE, returncode=0)
            formatted = []
            for relpath in changed:
                with open(os.path.join(scratch, relpath), "rb") as handle:
                    formatted.append((relpath, handle.read()))
            return MavenFormatterCorrection(MAVEN_FORMATTER_APPLIED, formatted=tuple(formatted), returncode=0)
        finally:
            self._owned_trees.discard(scratch)
            remove_ephemeral_cache(scratch)  # never raises and never changes the outcome decided above

    def _acquire_maven_tooling(self, goals: List[str], cache_dir: str, timeout: int) -> Dict[str, Any]:
        """D2B: resolve exactly the plugins ``goals`` invoke - nothing of the
        candidate runs. One registry-scoped process in an empty Kriya-owned
        directory: ``mvn <coordinate>:help`` per plugin (a prefix the POM does
        not declare is resolved the way Maven itself resolves it, from the
        plugin groups' metadata)."""
        coordinates = []
        for goal in self._maven_plugin_goals(goals):
            plugin = goal.rsplit(":", 1)[0]
            coordinate = (self._declared_maven_plugin(plugin) or plugin) if ":" not in plugin else plugin
            if coordinate not in coordinates:
                coordinates.append(coordinate)
        desc = f"mvn {' '.join(c + ':help' for c in coordinates)} (tooling only)"
        argv = maven_verification_argv(["mvn", "-B", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", *(c + ":help" for c in coordinates)])
        # MAVEN-TOOLING-SCRATCH-CLEANUP-001: the empty working directory is an explicitly owned, unique scratch unit (the ephemeral-unit primitive: pid marker, under the
        # state root, swept by a later scope once its owner process is dead), NOT a ``TemporaryDirectory``. Its removal happens after the last use and can never change the
        # outcome: MEASURED on Docker Desktop (macOS), the host could not delete the directory for 0.5-2.3 s after a container with read-only mask mounts exited, and the
        # ``TemporaryDirectory`` exit raised that PermissionError out of a successful acquisition. Only setup/use failures are semantic; a failed disposal is logged with the
        # exact path (``remove_ephemeral_cache``) and the residue is left for the dead-owner sweep.
        empty = create_ephemeral_cache(self._state_root(), "tooling")
        self._owned_trees.add(empty)  # Kriya created it and removes it below: a Git-metadata mount target may be prepared in it
        try:
            result = self._run_cmd_with_timeout(
                argv, cwd=empty, timeout=timeout, network=NetworkAuthority.DEPENDENCY_REGISTRY_ONLY, acquisition=True,
                dependency_cache_path=cache_dir, dependency_cache_writable=True, workspace_path=empty,
            )
        except ContainmentSetupError:
            raise  # SEC-006: a setup failure is never an ordinary acquisition outcome
        except Exception as e:
            logger.warning(f"Maven tooling acquisition ({desc}) failed to invoke: {e}")
            return acquisition_evidence(argv, None, reason=f"failed to invoke: {type(e).__name__}: {e}")
        finally:
            self._owned_trees.discard(empty)
            remove_ephemeral_cache(empty)  # never raises and never changes the outcome decided above
        log_acquisition_outcome("maven", desc, returncode=result["returncode"], timed_out=result.get("timeout", False))
        _log_acquisition_errors(desc, result)
        return acquisition_evidence(argv, result)

    # The floor of the bound on the dependency-resolution phase of a runtime acquisition (a cold resolution of a real project's dependencies outlasts a
    # runtime step's own 90 s); the run's root deadline still caps it.
    _RUNTIME_DEPENDENCY_ACQUISITION_SECONDS = 300

    def _acquire_maven_project_dependencies(self, cwd: str, cache_dir: str, timeout: int) -> Dict[str, Any]:
        """R3 (owner decision, Option A): the runtime-local dependency acquisition. A runtime command such as ``mvn exec:java`` needs the project's
        dependencies (``exec:java`` resolves TEST scope) and, since the dependency layer is per verification scope and ephemeral, nothing an earlier
        gate fetched is there: ``mvn dependency:resolve`` of the project resolves them into THIS scope's layer, registry-scoped (the one acquisition
        authority, ``NetworkAuthority.DEPENDENCY_REGISTRY_ONLY``). It resolves and downloads; it compiles nothing and runs neither the candidate
        application nor its tests (so a defect in the candidate's sources is never an acquisition failure), and its outcome is never a verdict: the
        exact offline run that follows decides, and a dependency that is still missing is the ``MAVEN_ACQUISITION_INCOMPLETE:`` no-verdict. ``-fae``:
        in a reactor every module's own dependencies are fetched even when a reactor-internal one cannot be resolved without a build."""
        argv = maven_verification_argv(["mvn", "-B", "-fae", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", "dependency:resolve"])
        desc = "mvn dependency:resolve (runtime dependencies)"
        try:
            result = self._run_cmd_with_timeout(
                argv, cwd=cwd, timeout=timeout, network=NetworkAuthority.DEPENDENCY_REGISTRY_ONLY, acquisition=True,
                dependency_cache_path=cache_dir, dependency_cache_writable=True,
            )
        except ContainmentSetupError:
            raise  # SEC-006: a setup failure is never an ordinary acquisition outcome
        except Exception as e:
            logger.warning(f"Maven runtime dependency acquisition ({desc}) failed to invoke: {e}")
            return acquisition_evidence(argv, None, reason=f"failed to invoke: {type(e).__name__}: {e}")
        log_acquisition_outcome("maven", desc, returncode=result["returncode"], timed_out=result.get("timeout", False))
        _log_acquisition_errors(desc, result)
        return acquisition_evidence(argv, result)

    def _with_dependency_absence(self, marked: Dict[str, Any], snapshot: Mapping[str, Any], acquisition: Any, offline_output: str, cwd: str,
                                 cache_dir: str) -> Dict[str, Any]:
        """ADAPTIVE-DEPENDENCY-CLOSURE-001: ``marked`` (an acquisition-incomplete result) with ``dependency_absence`` when the resolver records of the
        completed registry-scoped acquisition prove that the coordinate the offline retry still lacks exists in none of the approved registries. Ownership is
        NOT decided here: the record names the pristine workspace's build descriptors so the gate orchestrator can tell a candidate-introduced POM from a
        baseline that was already unresolvable."""
        phases = [acquisition]
        if isinstance(acquisition, Mapping) and isinstance(acquisition.get("dependency_resolution"), Mapping):
            phases.append(acquisition["dependency_resolution"])   # runtime: the plugin phase AND the project dependency phase must both have completed
        incomplete_phase = next((p for p in phases if not (isinstance(p, Mapping) and p.get("invoked") is True and not p.get("timeout")
                                                        and isinstance(p.get("returncode"), int))), None)
        hosts = list(self.autonomy_cfg.acquisition_registry_hosts)
        mirror = getattr(self.autonomy_cfg, "acquisition_registry_mirror", None)
        if mirror:
            hosts.append(str(mirror).split("://", 1)[-1].split("/", 1)[0].split(":")[0])
        verdict = maven_absence_verdict(
            snapshot if snapshot else None, phases[-1] if incomplete_phase is None else incomplete_phase, offline_output, approved_hosts=hosts,
            model_text_untrustworthy=maven_model_text_assessment(cwd).text_untrustworthy)
        if verdict["verdict"] == ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES and verdict["gav"].rsplit(":", 1)[0] in _reactor_coordinates(cwd):
            # A module of the project's own reactor is never "absent from a registry": it is built, not downloaded (a selection without -am, an uninstalled sibling).
            verdict = {"verdict": "INCONCLUSIVE", "reason": "REACTOR_COORDINATE", "detail": verdict["gav"]}
        if verdict["verdict"] != ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES:
            logger.info("Dependency absence not established (%s%s): the acquisition-incomplete stop stands.", verdict["reason"],
                        f": {verdict['detail']}" if verdict.get("detail") else "")
            return marked
        project_pom = os.path.join(cwd, "pom.xml")
        verdict["ancestry"] = maven_absence_ancestry(cache_dir, project_pom, verdict["gav"]) if os.path.isfile(project_pom) else None
        verdict["base_build_descriptors"] = self._base_build_descriptors()
        verdict["approved_hosts"] = sorted(set(hosts))
        logger.warning("%s: %s (repositories %s; via %s).", ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES, verdict["coordinate"],
                       ", ".join(verdict["repositories"]), " -> ".join(verdict["ancestry"]) if verdict["ancestry"] else "ancestry not proven by cached POMs")
        result = dict(marked)
        result["dependency_absence"] = verdict
        return result

    def _base_build_descriptors(self) -> Optional[List[str]]:
        """The Maven build descriptors (``pom.xml``) of the PRISTINE workspace (``original_workspace_path``), relative paths; None when this validator has no
        distinct pristine workspace (a replay copy is its own original): ownership then cannot be shown and the stop stays an environment stop."""
        base = self.original_workspace_path
        if base is None or os.path.realpath(base) == os.path.realpath(self.workspace_path) or not os.path.isdir(base):
            return None
        found: List[str] = []
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in (KRIYA_DIRECTORY_NAME, ".git", "target", "node_modules")]
            if "pom.xml" in files:
                found.append(os.path.relpath(os.path.join(root, "pom.xml"), base).replace(os.sep, "/"))
        return sorted(found)

    def _acquisition_incomplete(self, result: Dict[str, Any], goals: List[str], why: str) -> Dict[str, Any]:
        """``result`` marked as a dependency-acquisition gap (the
        ``MAVEN_ACQUISITION_INCOMPLETE:`` marker callers classify), never as
        a defect of the generated code."""
        marked = dict(result)
        # JVM-TEST-PHASE-001 (WS3-A): the same fact as the stderr marker below, as a typed field, so a consumer never re-reads the text. It is NOT
        # stronger evidence than the closed missing-dependency signature classifier that produced it: it only transports that demotion.
        marked["acquisition_incomplete"] = True
        marked["stderr"] = (
            f"{self._MAVEN_ACQUISITION_INCOMPLETE_MARKER} offline execution for goals {goals!r} "
            f"reports a missing dependency/plugin: {why} - this is a dependency-acquisition gap, "
            f"not necessarily a defect in the generated code.\n{result.get('stderr', '')}"
        )
        return marked

    @_verification_gate("pom_validate")
    def run_pom_validate(self) -> Dict[str, Any]:
        """Cheap, semantic-level pre-check for a Maven pom.xml - catches a
        well-formed-but-wrong POM (e.g. the wrong root element, a missing
        <modelVersion>, malformed coordinates) before paying for the full
        compile gate's own dependency resolution + javac invocation.

        Motivation: find_structural_corruption() (kriya/workflow/edit_safety.py)
        already checks pom.xml is well-formed XML, but "well-formed" and
        "a valid Maven POM" are different questions - confirmed live,
        2026-08-16 (ignite_qpid_person, run b-6): a pom.xml whose root element
        was <plugin> instead of <project> is perfectly valid XML, passed that
        check cleanly, and was only caught by a full `mvn compile` - by which
        point every other file in the batch had already been written for
        nothing, since nothing else in the project could possibly compile
        without a usable POM.

        `mvn validate` is the Maven lifecycle's own first phase - it checks the
        POM's own shape (coordinates, model version, structure) without
        resolving the transitive dependency graph needed for compilation or
        invoking javac, so a genuinely broken POM fails fast without incurring
        that cost. Deliberately NOT run with --offline: run_compile_check()'s
        own `mvn clean compile` doesn't use it either, and introducing an
        inconsistency here would risk a spurious offline-only failure that has
        nothing to do with the POM itself.

        Returns the same {"success": bool, "output": str} shape as
        run_compile_check(), and is a no-op success (nothing to validate) if
        the project has no pom.xml at all - callers gate on whether pom.xml
        exists/was just written, but this stays safe to call unconditionally."""
        pom_path = os.path.join(self.workspace_path, "pom.xml")
        if not os.path.exists(pom_path):
            return {"success": True, "output": "No pom.xml to validate."}
        try:
            res = self._run_maven_cmd(["validate"], cwd=self.workspace_path, timeout=120)
            if res.get("target_started") is False:
                # The containment backend reports that `mvn` itself never started (missing / not executable / a directory): the same toolchain problem as the host spawn failure below.
                # The verdict is unchanged and stays fail-closed (an environment outcome, never a POM defect, no retry). A backend's bind-source refusal additionally carries the typed diagnostic with the
                # host facts captured when the backend returned (DEMO-RESET-REUSES-DOCKER-BIND-ANCESTOR-PATH-001).
                diagnostic = res.get("infrastructure_diagnostic")
                note = infrastructure_diagnostic_line(diagnostic)
                outcome = {"success": False, "environment_reason_code": MAVEN_INVOCATION_FAILED,
                           "output": f"Failed to invoke mvn validate: the contained mvn did not start:\n{res.get('stderr', '')}".rstrip() + (f"\n{note}" if note else "")}
                if diagnostic:
                    outcome["infrastructure_diagnostic"] = diagnostic
                return outcome
            if res["returncode"] == 0:
                return {"success": True, "output": "Maven POM validation succeeded."}
            captured = f"{res.get('stdout', '')}\n{res.get('stderr', '')}"
            # F7 (owner decision): only a Maven that RAN and rejected the POM with trustworthy model diagnostics convicts it. A timeout (ProcessController: returncode -1 +
            # timeout=True), a signal kill, resolution / transfer evidence, or a non-zero exit with no interpretable diagnostics is NO verdict: an environment outcome with the
            # captured output preserved, never a POM defect and never offered to the Developer for repair.
            # Step-3 residuals (owner decision B-prime): a line break in a candidate field Maven echoes makes the combined text unattributable, so no text-derived verdict is drawn from it.
            contaminated = maven_model_text_assessment(self.workspace_path).contaminated
            code = classify_maven_validate_failure(res["returncode"], bool(res.get("timeout")), captured, model_text_contaminated=contaminated)
            if code is None:
                return {"success": False, "output": f"Maven POM validation failed:\n{res['stdout']}\n{res['stderr']}"}
            result: Dict[str, Any] = {"success": False, "environment_reason_code": code, "returncode": res["returncode"],
                                      "output": f"Maven returned no trustworthy POM-validation verdict ({code}):\n{captured}"}
            if contaminated is not None:
                result["model_text_contamination"] = contaminated
            if res.get("timeout"):
                result["timed_out"] = True
            return result
        except OSError as e:
            # 'mvn' itself isn't on PATH (FileNotFoundError), isn't executable, or the process could not be started - a
            # toolchain problem, not a POM defect: returned (never swallowed into a pass) with a typed `environment_reason_code`, so the
            # gate raises the existing verification_infrastructure_failure and the Developer is never asked to repair a POM that was not judged.
            return {"success": False, "environment_reason_code": MAVEN_INVOCATION_FAILED, "output": f"Failed to invoke mvn validate: {e}"}
        except ContainmentSetupError:
            # SEC-002 (2026-09-12): a containment/resource setup failure
            # (docker daemon unreachable, NET_ADMIN unavailable, proxy/
            # firewall setup failure, etc.) must never be treated as an
            # ordinary "mvn validate could not be run, skip it" toolchain
            # gap - unlike FileNotFoundError above, this is not a benign
            # "tool missing" case, it is a security-significant setup
            # failure that must propagate to the same containment-failure
            # classification every other contained call site uses
            # (kriya/workflow/retry_strategy.py's handle_attempt_failure),
            # never silently reported as gate PASS.
            raise
        # Nothing else is caught. This gate used to end in `except Exception: return {"success": True, ...skipped, not confirmed
        # valid}`, so an unexpected failure (a policy denial from the command audit, a coding error) read as a PASS of the
        # pom_validate gate. Now it propagates: _verification_gate records it and the attempt handler classifies it, never a pass.

    # DEPENDENCY-CLASS-INSPECTION-001: whether inspect_external_class can answer at all. False while resolve_maven_classpath() is the S8
    # stub below; the self-correction loop then reports a capability limit, never a missing class (live run 20261214T201414-362d9aff).
    external_class_inspection_supported = False

    def resolve_maven_classpath(self) -> Optional[str]:
        """The full Maven classpath (including transitive dependencies) for inspect_external_class() below, or None.

        S8: always None. The lookup ran ``mvn dependency:build-classpath -Dmdep.outputFile=<temp file>`` on the HOST, which is project-controlled
        execution; contained, ``-Dmdep.outputFile`` needs a path OUTSIDE the workspace mount (a system temp file a container cannot see or write),
        so it was never wired onto the contained path (SEC-001-P6 Stage 2) and the contained default has returned None since S7. Contract kept: an
        optional recovery-tool lookup that returns nothing is an honest degrade, never a gate and never a bypass of anything security-relevant."""
        return None

    # ADAPTIVE-DEPENDENCY-API-001: the class index of this validator's last indexed build check (``run_compile_check(index_classpath=True)``),
    # bound to the build-descriptor bytes that build ran on. Cleared by the adaptive conversation at its start; never persisted.
    dependency_class_index: Optional[ClassIndex] = None

    def reset_dependency_class_index(self) -> None:
        self.dependency_class_index = None

    def current_dependency_class_index(self) -> Optional[ClassIndex]:
        """The last indexed build's class index while the candidate's build descriptors are byte-identical to what that build ran on; else None (and
        dropped): a changed POM may resolve a different classpath, so nothing of the old one is reused."""
        index = self.dependency_class_index
        if index is None:
            return None
        if build_descriptor_digests(self.workspace_path) != index.bound_descriptors:
            self.dependency_class_index = None
            return None
        return index

    def index_dependency_classpath(self, build_root: str) -> None:
        """ADAPTIVE-DEPENDENCY-API-001: called inside the compile gate's scope right after an indexed Maven build: reads the ``dependency:list`` files the
        build wrote under ``build_root`` (the gate's view) and the jars they name in this scope's layer. Never raises: no listing (the build stopped before
        resolving) leaves no index."""
        self.dependency_class_index = None
        listings = []
        try:
            for current, dirs, files in os.walk(build_root):
                dirs[:] = sorted(d for d in dirs if d not in (".git", KRIYA_DIRECTORY_NAME, "node_modules", "classes", "test-classes", "generated-sources"))
                if os.path.basename(current) == "target" and MAVEN_DEPENDENCY_LIST_FILE in files:
                    path = os.path.join(current, MAVEN_DEPENDENCY_LIST_FILE)
                    if os.path.islink(path) or os.path.getsize(path) > MAX_LISTING_BYTES:
                        logger.info("Classpath index: %s skipped (a link or over %d bytes)", os.path.relpath(path, build_root), MAX_LISTING_BYTES)
                        continue
                    with open(path, encoding="utf-8", errors="replace") as handle:
                        listings.append(handle.read())
            if not listings:
                logger.info("Classpath index: the build wrote no dependency listing (it stopped before resolving its dependencies); no index")
                return
            index = build_class_index(listings, cache_dir=self._maven_cache_dir(), container_root=MAVEN_CACHE_MOUNT,
                                      bound_descriptors=build_descriptor_digests(build_root))
        except (OSError, DependencyCacheError) as error:
            logger.warning("Classpath index not built: %s: %s", type(error).__name__, error)
            return
        self.dependency_class_index = index
        logger.info("Classpath index: %d artifacts, %d classes (identity %s)%s", len(index.artifacts), len(index.classes), index.identity[:16],
                    f"; INCOMPLETE: {'; '.join(index.incomplete[:3])}" if index.incomplete else "")

    @_verification_gate("classpath_inspection")
    def inspect_external_class(self, fully_qualified_class_name: str) -> Optional[str]:
        """ADAPTIVE-DEPENDENCY-API-001: what THIS build's resolved classpath holds for a class that is not a workspace file - presence, artifact and
        scope, or the classes of the same simple name - read from the class index of the last indexed build check (``current_dependency_class_index``).
        None when there is no valid index (no indexed check yet, or the build descriptors changed since): the caller then says the lookup is
        unavailable, never that the class is missing. Nothing is executed (the earlier host ``javap`` lookup is gone with it).

        Historical note: deterministic ground truth for an external dependency's REAL
        public API surface, instead of trusting the model's own (possibly
        hallucinated) memory of a third-party library's method/constructor
        signatures - the gap that let a package-mismatch/build-layout guess
        go uncorrected earlier this same investigation, just one level up
        the stack: an external class is invisible to DependencyGraph/
        RepositoryAnalyzer entirely (they only ever index files physically
        inside the workspace), so no amount of workspace-local static
        analysis can ever reach it. `javap -public` against the real,
        resolved classpath returns only the public method/constructor
        signatures (small, structured output) - not a full decompile, same
        "small-argument-out" property read_file already has for workspace
        source. Returns None if the classpath can't be resolved or the
        class genuinely isn't found on it - the caller reports an honest
        "not found" to the model, never fabricates a shape."""
        index = self.current_dependency_class_index()
        return describe_class_lookup(index, fully_qualified_class_name) if index is not None else None

    @_verification_gate("compile")
    def run_compile_check(self, files: List[str], *, deadline: Optional[float] = None, whole_build: bool = False,
                          resolve_test_scope: bool = False, index_classpath: bool = False) -> Dict[str, Any]:
        """Runs language-specific compilation check on changed files.

        ``deadline`` (D3): the run's root generation deadline, when the check
        runs as a runtime-verification prerequisite; the Maven compile is then
        bounded by what remains of it. The ordinary compile gate passes none.
        ``whole_build`` (MAVEN-COMPILE-GATE-SCOPE-001): build every module of a Maven reactor instead of the modules owning ``files``; only the
        runtime prerequisite asks for it (the deadline cannot tell it apart: a run without a generation budget has none).
        ``resolve_test_scope`` (ADAPTIVE-DEPENDENCY-CLOSURE-001, Maven): the build runs to ``test-compile`` so the dependency scopes the test and run gates need are
        resolved by this check too; asked for by the Developer's in-conversation check after it changed a build descriptor, never by the compile gate.
        ``index_classpath`` (ADAPTIVE-DEPENDENCY-API-001, Maven): the same contained invocation also lists the resolved dependencies (``dependency:list``),
        and the class index is rebuilt from it (``dependency_class_index``); asked for by the Developer's in-conversation check only."""
        self.compile_whole_build = whole_build is True
        self.compile_resolves_test_scope = resolve_test_scope is True
        self.compile_indexes_classpath = index_classpath is True
        if self.compile_indexes_classpath:
            self.dependency_class_index = None     # this check's build is the only source; a failed listing leaves none, never the previous one
        try:
            return self._run_compile_check(files, deadline=deadline)
        finally:
            self.compile_whole_build = False
            self.compile_resolves_test_scope = False
            self.compile_indexes_classpath = False

    def _run_compile_check(self, files: List[str], *, deadline: Optional[float]) -> Dict[str, Any]:
        if not files:
            # COMPILE-CHECK-EMPTY-LIST-SUCCESS-001: nothing was compiled. Still not a failure (a run that wrote nothing has nothing to
            # compile), but worded with the UNCONFIRMED_GATE_MARKERS so no authority path ever counts it as a verified compile.
            return {"success": True, "output": NO_FILES_TO_COMPILE}

        # A from-scratch workspace can be marker-free when the validator is
        # constructed and gain its first source file moments later during the
        # Developer stage. Refresh only an unknown result at the gate boundary;
        # established stack decisions remain stable.
        if self.stack == "unknown":
            self.stack = self._detect_stack()
            self._resolve_toolchain_identity()

        if self.stack == "python":
            return PIP.compile(self, files, deadline=deadline)

        elif self.stack == "java":
            # The build adapters in precedence order (Maven: dependency
            # regression, then mvn clean compile; Gradle: compileJava); None:
            # not decided, continue with the next one, then javac.
            for adapter in BUILD_ADAPTERS:
                if adapter.language == "java":
                    decided = adapter.compile(self, files, deadline=deadline)
                    if decided is not None:
                        return decided

            # 3. No build adapter decided: the raw javac fallback (JAVAC).
            return JAVAC.compile(self, files, deadline=deadline)

        elif self.stack == "ruby":
            errors = []
            for f in files:
                if f.endswith(".rb"):
                    full = os.path.join(self.workspace_path, f)
                    if os.path.exists(full):
                        try:
                            res = self._run_cmd_with_timeout(["ruby", "-c", full], cwd=self.workspace_path)
                            if res.get("target_started") is False:  # R-13: nothing was checked
                                return self._validation_result(False, res.get("stderr", ""), res)
                            if res["returncode"] != 0:
                                errors.append(f"Ruby syntax error in {f}:\n{res['stderr']}")
                        except ContainmentSetupError:
                            # SEC-002 (2026-09-12): must propagate, not be
                            # reported as an ordinary "Ruby runtime
                            # execution failed" toolchain/code problem.
                            raise
                        except Exception as e:
                            return {"success": False, "output": f"Ruby runtime execution failed: {e}"}
            if errors:
                return {"success": False, "output": "\n".join(errors)}
            return {"success": True, "output": "Ruby files syntax check passed."}

        # "unknown" - no Java/Python/Ruby markers matched. success: True so an
        # unsupported stack doesn't fail the retry loop forever over a gate that
        # was never going to pass, but the message is honest about zero real
        # validation having happened - never claim a check that didn't run.
        return {
            "success": True,
            "output": (
                "No compile check available: workspace does not match a supported "
                "stack (Java/Python/Ruby). Quality gate skipped, NOT confirmed to compile."
            ),
        }

    @_verification_gate(ACCEPTANCE_GATE)
    def run_acceptance(self, runner_script: str, arguments: Sequence[str]) -> Dict[str, Any]:
        """FS-1C2 B2-a: the operator's acceptance file, run by Kriya's own
        runner script (``runner_script``, workspace-relative, staged by
        kriya/workflow/acceptance_oracle.py) in the project's interpreter, never the
        repository's test configuration. ``python -I -B``: no environment
        paths, no script directory on ``sys.path``, no bytecode written into
        the candidate. The ordinary test gate (``run_tests``) is untouched.
        The result carries this invocation's TestExecutionReport."""
        binding = self._bind_test_report()
        try:
            interpreter, install_error = self._resolve_python_interpreter()
            if self.python_environment_error is not None:
                code, message = self.python_environment_error
                return {"success": False, "output": message,
                        "environment_reason_code": code, "python_interpreter": self.python_interpreter_provenance,
                        "test_execution": test_execution.collect(binding).to_dict()}
            if install_error:
                return {"success": False, "output": install_error,
                        "python_interpreter": self.python_interpreter_provenance,
                        "test_execution": test_execution.collect(binding).to_dict()}
            cmd = [interpreter, "-I", "-B", runner_script]
            if binding.pytest_argument:
                cmd.append(binding.pytest_argument)
            cmd.extend(arguments)
            # OI-142: Kriya's staged runner/ini/request are DECLARED inputs of this gate (copied into its view), the observations
            # the runner writes beside them its DECLARED output (copied back); nothing else crosses.
            staging = os.path.dirname(runner_script)
            staged = self._stage_declared_directory(staging) if staging else ()
            res = self._run_cmd_with_timeout(cmd, cwd=self.workspace_path)
            if staging:
                self._collect_declared_outputs(staging, staged)
        except BaseException:
            test_execution.collect(binding)  # removes Kriya's own report destination
            raise
        binding.observe(res)
        result = self._validation_result(res["returncode"] == 0, res["stdout"] + "\n" + res["stderr"], res)
        result["test_execution"] = test_execution.collect(binding).to_dict()
        return result

    @_verification_gate("tests")
    def run_tests(self, target_test: Optional[Union[str, Sequence[str]]] = None, *,
                  module: Optional[str] = None, regression_comparison: bool = False) -> Dict[str, Any]:
        """The test gate (``_run_tests``), bound to a fresh structured report
        destination before it runs; the result carries the
        TestExecutionReport of exactly this invocation as ``test_execution``
        (FS-1A, kriya/tools/test_execution.py): which test identities ran
        and how, or INDETERMINATE - never inferred from console text.

        ``module`` (JVM only, JVM-MODULE-OWNERSHIP-001) runs the selected class in that declared build module of a
        multi-module build (Gradle ``:module:test``, Maven ``-pl module``) instead of selecting it across the whole
        build; None is every other caller, unchanged.

        ``regression_comparison`` (MAVEN-REGRESSION-FAE-001): this whole-suite run is the one the full-regression baseline is compared
        with - the baseline capture and its replay, a candidate or verification-only suite judged against that baseline, the terminal
        regression. Only such a run sets it, so baseline and candidate execute the same command; the Maven adapter then continues past a
        failing module (``-fae``) instead of skipping every later module. Ignored with a selection (``target_test`` / ``module``) and by
        every other build system."""
        binding = self._bind_test_report()
        self.test_report_binding = binding
        try:
            if module:
                result = self._run_tests(target_test, module=module)
            elif regression_comparison and target_test is None:
                result = self._run_tests(None, regression_comparison=True)
                if isinstance(result, dict):
                    result["regression_comparison"] = True   # which command ran: the prior-full-suite record's identity depends on it
            else:
                result = self._run_tests(target_test)
        except BaseException:
            test_execution.collect(binding)  # removes Kriya's own report destination
            raise
        finally:
            self.test_report_binding = None
        if isinstance(result, dict):
            report = test_execution.collect(binding)
            result["test_execution"] = report.to_dict()
            pytest_evidence = report.pytest_evidence()
            if pytest_evidence is not None:
                # REG-R1: per-test evidence for the regression authority.
                result["pytest_evidence"] = pytest_evidence
            inconsistency = test_execution.evidence_inconsistency(report) if result.get("success") else None
            if inconsistency:
                # JUNIT-COUNTS-INCONSISTENT-GATE-SUCCESS-001: the process
                # exited 0, but the structured evidence of this invocation
                # does not support a verdict - no PASS is claimed; the
                # console text never decides.
                result["success"] = False
                result["reason_code"] = test_execution.TEST_EVIDENCE_INCONSISTENT
                result["output"] = (
                    f"{test_execution.TEST_EVIDENCE_INCONSISTENT}: the test process exited 0 but its structured "
                    f"report is not authoritative ({inconsistency}); a passing verdict is not claimed without "
                    f"consistent evidence.\n{result.get('output', '')}")
        return result

    def test_runner(self) -> str:
        """The runner the test gate will invoke for this workspace
        (``pytest``, ``maven``, ``gradle``, ``javac``, ``rspec``, ``none``)."""
        return self._test_runner()

    def _test_runner(self) -> str:
        """The runner the test gate will invoke for this workspace."""
        if self.stack == "python":
            return "pytest"
        if self.stack == "java":
            for adapter in BUILD_ADAPTERS:
                if adapter.language == "java" and adapter.detects(self.workspace_path):
                    return adapter.build_system
            return "javac"
        return "rspec" if self.stack == "ruby" else "none"

    def _bind_test_report(self) -> "test_execution.ReportBinding":
        runner = self._test_runner()
        try:
            return test_execution.prepare(self.workspace_path, runner)
        except OSError as error:  # no fresh destination: the invocation has no structured evidence
            return test_execution.ReportBinding(
                gate_id="", runner=runner, workspace=self.workspace_path,
                unsupported=f"REPORT_DESTINATION_UNAVAILABLE:{type(error).__name__}")

    def _run_tests(self, target_test: Optional[Union[str, Sequence[str]]] = None, *,
                   module: Optional[str] = None, regression_comparison: bool = False) -> Dict[str, Any]:
        """Runs tech-stack specific test execution suite.

        `target_test` accepts either a single string (unchanged, existing
        contract - every pre-existing caller keeps working identically) or
        an ordered sequence of strings (VAL-001 G1-R3: brownfield PRE/POST
        baseline comparison needs to select several specific test files at
        once - e.g. the calibrated `tests/test_csharp_type_resolution.py` +
        `tests/test_csharp_member_calls.py` pair). A sequence is NEVER
        joined into one string and NEVER shell-interpreted - each element
        becomes its own separate argv entry to the underlying test-runner
        subprocess, structurally, the same way a real shell would word-split
        several unquoted paths - see PipBuildAdapter.run_tests
        (kriya/capabilities/pip.py) for the one place this actually matters today (a single opaque argv token
        containing a space is not multiple paths to pytest's own arg
        parser - proven empirically during G1-R3 PREPARE, not assumed)."""
        target_test_list: Optional[List[str]] = None
        if target_test is not None:
            target_test_list = [target_test] if isinstance(target_test, str) else list(target_test)
        try:
            if self.stack == "python":
                return PIP.run_tests(self, target_test_list)

            elif self.stack == "java":
                # target_test comes from extract_target_test() as a raw file path
                # (e.g. "src/test/java/com/example/ProtocolTest.java") - Maven's
                # -Dtest= and Gradle's --tests both expect a class name, not a
                # path, and silently match nothing if given one. Confirmed live,
                # 2026-08-07 (kriya-protocol-parser-app): passing the raw path
                # verbatim made the targeted-test gate structurally unable to
                # ever pass ("No tests matching pattern ... were executed!"),
                # burning the entire retry budget on a Kriya-side invocation bug
                # the generated code had no way to fix - the model's own fix-
                # analysis correctly noticed the pattern was wrong every time but
                # could only ever regenerate ITS OWN files, not Kriya's command
                # construction. The bare (unqualified) class name is enough -
                # both Surefire and Gradle's test filter resolve it via classpath
                # scanning regardless of package, avoiding any need to guess the
                # src-root convention (which isn't always the same layout - see
                # the src/main/python vs flat layout drift documented elsewhere
                # in this project).
                # Multi-target selection is a Python-stack (pytest) concept
                # only today (VAL-001 G1-R3) - Java honors just the first
                # target, unchanged single-target behavior for the common
                # (and, so far, only real) case of one string being passed.
                java_test_class = (
                    os.path.splitext(os.path.basename(target_test_list[0]))[0] if target_test_list else None
                )
                for adapter in BUILD_ADAPTERS:
                    if adapter.language == "java" and adapter.detects(self.workspace_path):
                        if module:
                            if not getattr(adapter, "supports_modules", False):
                                return {"success": False, "output": (
                                    f"A module-qualified test run ({module}) is not supported by the "
                                    f"{adapter.build_system} adapter; nothing was run.")}
                            return adapter.run_tests(self, java_test_class, module=module)
                        if regression_comparison and java_test_class is None and getattr(adapter, "supports_regression_comparison", False):
                            return adapter.run_tests(self, None, regression_comparison=True)
                        return adapter.run_tests(self, java_test_class)
                if module:
                    return {"success": False, "output": f"A module-qualified test run ({module}) needs a Maven or Gradle build."}
                return JAVAC.run_tests(self, java_test_class)
 
            elif self.stack == "ruby":
                # A fresh sandbox never has gems installed, so `bundle exec rspec`
                # fails with "bundler: command not found: rspec" regardless of what
                # the model writes - confirmed live (eval harness batch
                # 20260804-115621) burning a full retry budget on correct Ruby code
                # for exactly this reason. `bundle install` needs a real Gemfile to
                # act on; without one, skip straight to the exec attempt below,
                # which still gets a chance via its own fallback.
                if os.path.exists(os.path.join(self.workspace_path, "Gemfile")):
                    # --path installs gems into a project-local, sandbox-writable
                    # directory instead of the host Ruby's own gem path - confirmed
                    # live (eval harness batch 20260804-151655) that a plain
                    # `bundle install` fails outright on an unmodified macOS system
                    # Ruby (no rbenv/rvm), whose gem directory is permission-
                    # protected and requires sudo the install can never provide
                    # non-interactively (Bundler::SudoNotPermittedError). --path is
                    # portable across Bundler 1.x/2.x and, once set, is remembered
                    # via .bundle/config for the `bundle exec` call below too - no
                    # other plumbing needed.
                    install_res = self._run_cmd_with_timeout(
                        ["bundle", "install", "--path", "vendor/bundle"], cwd=self.workspace_path
                    )
                    if install_res.get("target_started") is False:  # R-13: bundler never ran
                        return self._validation_result(False, install_res.get("stderr", ""), install_res)
                    if install_res["returncode"] != 0:
                        return {
                            "success": False,
                            "output": f"'bundle install' failed:\n{install_res['stdout']}\n{install_res['stderr']}",
                        }
                # Multi-target selection is a Python-stack (pytest) concept
                # only today - Ruby honors every target given (rspec accepts
                # multiple path args natively), same structural argv-extend
                # treatment as the Python branch above.
                cmd = ["bundle", "exec", "rspec"]
                if target_test_list:
                    cmd.extend(target_test_list)
                try:
                    res = self._run_cmd_with_timeout(cmd, cwd=self.workspace_path)
                except ContainmentSetupError:
                    # SEC-002 (2026-09-12): a containment/resource setup
                    # failure is not the ordinary "bundle exec rspec isn't
                    # set up right, try plain rspec" case this fallback
                    # exists for - falling through here would only ever
                    # re-hit the same unavailable backend via the plain
                    # rspec invocation below, wasting an attempt while
                    # hiding the real cause; must propagate immediately.
                    raise
                except Exception as e:
                    logger.debug(f"'bundle exec rspec' failed, falling back to plain 'rspec': {e}")
                    cmd = ["rspec"]
                    if target_test_list:
                        cmd.extend(target_test_list)
                    res = self._run_cmd_with_timeout(cmd, cwd=self.workspace_path)
                return self._validation_result(res["returncode"] == 0, res["stdout"] + "\n" + res["stderr"], res)  # R-13: a never-started rspec is typed there

            # "unknown" stack - same reasoning as run_compile_check: succeed so
            # the retry loop doesn't fail forever on a gate that can never run,
            # but say plainly that nothing was actually tested.
            return {
                "success": True,
                "output": (
                    "No test runner available: workspace does not match a supported "
                    "stack (Java/Python/Ruby). Quality gate skipped, NOT confirmed to pass."
                ),
            }

        except ContainmentSetupError:
            # SEC-002 (2026-09-12): must propagate to the existing
            # containment-failure classification (handle_attempt_failure),
            # never be reported as an ordinary "failed to execute local
            # test suite" gate failure - that framing would feed a real
            # infrastructure problem back into the model-repair retry loop
            # as if it were a fixable test/code defect.
            raise
        except Exception as e:
            return {"success": False, "output": f"Failed to execute local test suite: {e}"}

        return {"success": True, "output": "Stack test execution skipped."}

    def _python_environment_result_fields(self) -> Dict[str, Any]:
        """VERIFICATION-UNIT-ENV-FALLBACK-001: the typed code and the interpreter provenance of the last
        resolution, for a result built outside the test gate (runtime verification)."""
        fields: Dict[str, Any] = {}
        if self.python_interpreter_provenance is not None:
            fields["python_interpreter"] = self.python_interpreter_provenance
        if self.python_environment_error is not None:
            fields["environment_reason_code"] = self.python_environment_error[0]
        return fields

    def _substitute_python_interpreter(
        self, commands: List[List[str]]
    ) -> Tuple[Optional[List[List[str]]], Optional[str]]:
        """Rewrites any command's executable (index 0) from a bare "python" or
        Kriya's own sys.executable to the isolated project-local venv's
        interpreter (_resolve_python_interpreter()) when this workspace is
        Python and needs one - shared by run_app()/run_app_sequence() so
        Runtime Verification gets the SAME isolated, dependency-installed
        interpreter run_tests() already resolves for the test gate, instead
        of diverging and hitting the identical missing-dependency failure one
        gate later. Confirmed live, 2026-08-07 (django_healthcheck_gap, after
        the RepositoryAnalyzer manage.py-hallucination fix let this goal
        reach Runtime Verification for the first time): it did exactly that -
        'No module named django' via sys.executable, despite run_tests()'s
        own isolated venv already existing for this same workspace.

        A no-op (commands unchanged) for every non-Python stack, and for a
        Python workspace with no real requirements.txt.

        Returns (commands, None) on success, or (None, error_message) if
        resolving the interpreter itself hit a real pip install failure -
        treated as a hard failure here too (matching run_tests()'s own
        handling), since every command in the sequence would fail
        identically against a confusing 'module not found' symptom
        otherwise, rather than the real, potentially code-fixable
        dependency problem underneath it."""
        if self.stack != "python":
            return commands, None
        for cmd in commands:
            if cmd and (cmd[0] in PYTHON_LAUNCHERS or cmd[0] == sys.executable):
                return None, (f"EFFECTIVE_ARGV_NOT_RESOLVED: {' '.join(cmd)!r} reached the validator with an interpreter launcher instead of its effective argv "
                              f"({PROJECT_PYTHON_INTERPRETER}); the interpreter is never chosen after the command was approved, so nothing was prepared or executed.")
        interpreter, install_error = self._resolve_python_interpreter()
        if self.python_environment_error is not None:
            return None, self.python_environment_error[1]  # typed in the caller's result (environment_reason_code)
        if install_error:
            return None, install_error
        # "python3" added to the match set (SEC-001-P6 Stage 3, 2026-09-11):
        # a model-authored command can just as easily say "python3" as
        # "python" - without this, a command already spelled "python3"
        # would silently skip substitution and run against the container's
        # bare interpreter even when a project-local venv exists to use
        # instead (pre-existing gap, not contained-mode-specific, but only
        # actually noticed once "python3" itself became a real return value
        # of _resolve_python_interpreter's own default-interpreter case).
        # EFFECTIVE ARGV (RUNTIME-APPROVED-ARGV-VS-EXECUTED-INTERPRETER-001): this step never CHOOSES an interpreter. A command the caller resolved (``_resolve_run_command`` / ``effective_command``) names
        # ``PROJECT_PYTHON_INTERPRETER`` and passes through UNCHANGED; the only thing decided here is an ASSERTION that the environment Kriya just prepared is exactly that interpreter. A bare launcher that
        # reached this point was NOT effective-resolved - so what a human may have approved is not what would run - and is a typed refusal with nothing executed, never a rewrite.
        for cmd in commands:
            if not cmd:
                continue
            if cmd[0] == PROJECT_PYTHON_INTERPRETER:
                if interpreter != PROJECT_PYTHON_INTERPRETER:
                    return None, (f"EFFECTIVE_ARGV_INTERPRETER_MISMATCH: the command names {PROJECT_PYTHON_INTERPRETER} but the prepared project environment resolved to "
                                  f"{interpreter!r}; nothing was executed.")
        return commands, None

    @_verification_gate(RUNTIME_VERIFICATION_GATE)
    def run_app(self, command: List[str], timeout: int = 90) -> Dict[str, Any]:
        """Executes an already-resolved run command for a self-terminating/batch entrypoint
        (not a long-running server) inside the sandboxed workspace, and returns the raw
        execution result. Does not itself judge whether the output is CORRECT - only
        whether the process completed within the timeout and its exit code. Callers
        (the Runtime Verification Gate) are responsible for grading the captured output
        against the goal."""
        if not command:
            return {"success": False, "timed_out": False, "returncode": None, "output": "No run command provided."}
        commands, install_error = self._substitute_python_interpreter([command])
        if install_error:
            return {"success": False, "timed_out": False, "returncode": None, "output": install_error,
                    **self._python_environment_result_fields()}
        command = commands[0]
        not_ready, prerequisite = self._prepare_runtime([command])
        if not_ready is not None:
            return not_ready
        try:
            res = self._run_runtime_step(command, timeout)
        except ContainmentSetupError:
            # SEC-002 (2026-09-12): must propagate to the existing
            # containment-failure classification, not be reported as an
            # ordinary "failed to execute run command" runtime failure.
            raise
        except Exception as e:
            return {"success": False, "timed_out": False, "returncode": None, "output": f"Failed to execute run command: {e}"}
        return {
            "success": res["returncode"] == 0 and not res["timeout"],
            "timed_out": res["timeout"],
            "returncode": res["returncode"],
            "output": res["stdout"] + "\n" + res["stderr"],
            "runtime_prerequisite": prerequisite,
            "entrypoint_diagnosis": (self.diagnose_runtime_entrypoint(command)
                                     if res["returncode"] != 0 and not res["timeout"] else None),
        }

    RUNTIME_PREREQUISITE_FAILED = "RUNTIME_PREREQUISITE_FAILED"

    # D4: who chose the main class a runtime command actually runs.
    ENTRYPOINT_KRIYA_COMMAND = "KRIYA_COMMAND"
    ENTRYPOINT_CANDIDATE_BUILD_CONFIG = "CANDIDATE_BUILD_CONFIG"
    ENTRYPOINT_UNKNOWN = "UNKNOWN"
    _EXEC_PLUGIN = "exec-maven-plugin"
    _JAVA_OPTIONS_WITH_VALUE = frozenset({"-cp", "-classpath", "--class-path", "-p", "--module-path", "--add-opens",
                                          "--add-exports", "--add-modules", "--add-reads", "--patch-module"})

    def _exec_plugin_main_class(self, cli_properties: Dict[str, str]) -> Tuple[Optional[str], Optional[str], str]:
        """(value, config key, provenance) of the main class the project's own
        POM gives exec-maven-plugin's `mainClass`, by Maven's precedence for a
        command-line `exec:java`: the `default-cli` execution's configuration,
        else the plugin's own, else pluginManagement's - each of which beats a
        `-Dexec.mainClass` user property (measured, evidence/demo-defect-d4).
        A `${property}` value resolves from the command's -D properties
        (KRIYA_COMMAND) or the POM's <properties> (CANDIDATE_BUILD_CONFIG); a
        value it cannot resolve, or no local configuration under a <parent>
        (which may configure it), is UNKNOWN. No POM configuration at all:
        (None, None, KRIYA_COMMAND) - the command's property decides."""
        try:
            root = ET.parse(os.path.join(self.workspace_path, "pom.xml")).getroot()
        except (OSError, ET.ParseError):
            return None, None, self.ENTRYPOINT_UNKNOWN

        def local(element: ET.Element) -> str:
            return element.tag.rsplit("}", 1)[-1]

        def child(element: ET.Element, name: str) -> Optional[ET.Element]:
            return next((c for c in element if local(c) == name), None)

        def main_class(element: Optional[ET.Element]) -> Optional[str]:
            configuration = child(element, "configuration") if element is not None else None
            value = child(configuration, "mainClass") if configuration is not None else None
            return (value.text or "").strip() if value is not None else None

        properties = {local(e): (e.text or "").strip() for p in root if local(p) == "properties" for e in p}
        build = child(root, "build")
        candidates: List[Tuple[Optional[str], str]] = []
        for section, key_prefix in ((build, "build/plugins"), (child(build, "pluginManagement") if build is not None
                                                               else None, "build/pluginManagement/plugins")):
            plugins = child(section, "plugins") if section is not None else None
            for plugin in (plugins if plugins is not None else []):
                if local(plugin) != "plugin" or (child(plugin, "artifactId") is None
                                                  or (child(plugin, "artifactId").text or "").strip() != self._EXEC_PLUGIN):
                    continue
                key = f"{key_prefix}/plugin[{self._EXEC_PLUGIN}]"
                executions = child(plugin, "executions")
                for execution in (executions if executions is not None else []):
                    if (child(execution, "id") is not None and (child(execution, "id").text or "").strip() == "default-cli"
                            and main_class(execution) is not None):
                        candidates.append((main_class(execution), f"{key}/executions/execution[default-cli]/configuration/mainClass"))
                if main_class(plugin) is not None:
                    candidates.append((main_class(plugin), f"{key}/configuration/mainClass"))
        if not candidates:
            if child(root, "parent") is not None:
                return None, None, self.ENTRYPOINT_UNKNOWN
            return None, None, self.ENTRYPOINT_KRIYA_COMMAND
        value, key = candidates[0]
        reference = re.fullmatch(r"\$\{([^}]+)\}", value or "")
        if reference:
            name = reference.group(1)
            if name in cli_properties:
                return cli_properties[name], key, self.ENTRYPOINT_KRIYA_COMMAND
            if name in properties and "$" not in properties[name]:
                return properties[name], key, self.ENTRYPOINT_CANDIDATE_BUILD_CONFIG
            return None, key, self.ENTRYPOINT_UNKNOWN
        if not value or "$" in value:
            return None, key, self.ENTRYPOINT_UNKNOWN
        return value, key, self.ENTRYPOINT_CANDIDATE_BUILD_CONFIG

    def _exec_plugin_exec_main_class(self, cli_properties: Dict[str, str]) -> Tuple[Optional[str], Optional[str], str]:
        """EXEC-EXEC-ENTRYPOINT-DIAGNOSIS-001 (Stage C run 20261119T163313-acea6505: `mvn exec:exec` failed with
        ClassNotFoundException for the class the candidate's own pom.xml named, and nothing diagnosed it because only `exec:java`
        was read). (value, config key, provenance) of the Java main class a command-line `exec:exec` launches, read from the
        project's POM - and ONLY when that configuration proves it:

        - the exec-maven-plugin configuration is taken by the same precedence as `_exec_plugin_main_class` (the `default-cli`
          execution, the plugin, pluginManagement);
        - its `<executable>` is literally the Java launcher (`java`, or a path ending in `/java`, no property reference);
        - its `<arguments>` are read the way that launcher reads them: options first (an option taking a value consumes the next
          element, which may be `<classpath/>` / `<modulepath/>`), then the FIRST non-option argument is the main class. `-jar`,
          `-m` and `--module` launch no named class;
        - an argument that is one `${property}` is resolved from the command's -D properties (KRIYA_COMMAND) or the POM's
          `<properties>` (CANDIDATE_BUILD_CONFIG) before it is read.

        Anything else is UNKNOWN - never a guess from position: no such configuration (or one under a `<parent>` that may supply
        it), another executable, `-Dexec.executable` / `-Dexec.args` on the command (they replace the POM's program and arguments),
        an unresolved or partial property reference, or no non-option argument at all."""
        unknown = (None, None, self.ENTRYPOINT_UNKNOWN)
        if "exec.executable" in cli_properties or "exec.args" in cli_properties:
            return unknown
        try:
            root = ET.parse(os.path.join(self.workspace_path, "pom.xml")).getroot()
        except (OSError, ET.ParseError):
            return unknown

        def local(element: ET.Element) -> str:
            return element.tag.rsplit("}", 1)[-1]

        def child(element: Optional[ET.Element], name: str) -> Optional[ET.Element]:
            return next((c for c in element if local(c) == name), None) if element is not None else None

        def children(element: Optional[ET.Element]) -> List[ET.Element]:
            return list(element) if element is not None else []      # never an Element's truth value (empty = falsy)

        properties = {local(e): (e.text or "").strip() for p in root if local(p) == "properties" for e in p}
        build = child(root, "build")
        configurations: List[Tuple[ET.Element, str]] = []
        for section, key_prefix in ((build, "build/plugins"), (child(build, "pluginManagement"), "build/pluginManagement/plugins")):
            for plugin in children(child(section, "plugins")):
                artifact = child(plugin, "artifactId")
                if local(plugin) != "plugin" or artifact is None or (artifact.text or "").strip() != self._EXEC_PLUGIN:
                    continue
                key = f"{key_prefix}/plugin[{self._EXEC_PLUGIN}]"
                for execution in children(child(plugin, "executions")):
                    identifier, configuration = child(execution, "id"), child(execution, "configuration")
                    if (identifier is not None and (identifier.text or "").strip() == "default-cli"
                            and child(configuration, "arguments") is not None):
                        configurations.append((configuration, f"{key}/executions/execution[default-cli]/configuration"))
                if child(child(plugin, "configuration"), "arguments") is not None:
                    configurations.append((child(plugin, "configuration"), f"{key}/configuration"))
        if not configurations:
            return unknown
        configuration, key = configurations[0]
        executable = ((child(configuration, "executable").text or "").strip()
                      if child(configuration, "executable") is not None else "")
        if "$" in executable or os.path.basename(executable.replace("\\", "/")) != "java":
            return unknown

        def resolved(text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
            """(value, provenance, property name) of one argument's text; value None when it cannot be known."""
            reference = re.fullmatch(r"\$\{([^}]+)\}", text)
            if reference:
                name = reference.group(1)
                if name in cli_properties:
                    return cli_properties[name], self.ENTRYPOINT_KRIYA_COMMAND, name
                if name in properties and "$" not in properties[name]:
                    return properties[name], self.ENTRYPOINT_CANDIDATE_BUILD_CONFIG, name
                return None, None, name
            return text, self.ENTRYPOINT_CANDIDATE_BUILD_CONFIG, None

        items, index = children(child(configuration, "arguments")), 0
        while index < len(items):
            if local(items[index]) != "argument":
                return unknown                      # a classpath element where an option or the class is expected proves nothing
            value, provenance, name = resolved((items[index].text or "").strip())
            if not value:
                return unknown
            if value.startswith("-"):
                if value in ("-jar", "-m", "--module"):
                    return unknown
                index += 2 if value in self._JAVA_OPTIONS_WITH_VALUE else 1
                continue
            if "$" in value or not re.fullmatch(r"[\w$.]+", value):
                return unknown
            where = f"{key}/arguments/argument" + (f" = ${{{name}}}, properties/{name}"
                                                   if name and provenance == self.ENTRYPOINT_CANDIDATE_BUILD_CONFIG else "")
            return value, where, provenance
        return unknown

    def diagnose_runtime_entrypoint(self, command: List[str]) -> Optional[Dict[str, Any]]:
        """D4: a deterministic account of the main class a failed JVM runtime
        command ran - what was requested, what actually ran and who chose it,
        and whether the CURRENT source declares it and the fresh build (the D3
        prerequisite) produced it. Read from the command, the POM (as XML) and
        the tree; never from the model and never from output text alone.
        None for commands that do not launch a JVM main class."""
        if not command:
            return None
        tool, requested, effective, provenance, config_key = os.path.basename(command[0]), None, None, None, None
        if tool in ("mvn", "mvnw"):
            goals = [g for g in command[1:] if not g.startswith("-")]
            java_goal = any(g == "exec:java" or (g.endswith(":java") and self._EXEC_PLUGIN in g) for g in goals)
            # EXEC-EXEC-ENTRYPOINT-DIAGNOSIS-001: `exec:exec` launches whatever the POM's <executable>/<arguments> say; when that is
            # provably the Java launcher with a main class, it is diagnosed like any other JVM launch (exec:java is unchanged).
            exec_goal = any(g == "exec:exec" or (g.endswith(":exec") and self._EXEC_PLUGIN in g) for g in goals)
            if not java_goal and not exec_goal:
                return None
            cli = dict(arg[2:].split("=", 1) for arg in command[1:] if arg.startswith("-D") and "=" in arg)
            requested = cli.get("exec.mainClass")
            if java_goal:
                effective, config_key, provenance = self._exec_plugin_main_class(cli)
                if provenance == self.ENTRYPOINT_KRIYA_COMMAND and config_key is None:
                    effective = requested
            else:
                effective, config_key, provenance = self._exec_plugin_exec_main_class(cli)
        elif tool == "java":
            args, i = command[1:], 0
            while i < len(args) and args[i].startswith("-"):
                if args[i] in ("-jar", "--module", "-m"):
                    return None
                i += 2 if args[i] in self._JAVA_OPTIONS_WITH_VALUE else 1
            requested = effective = args[i] if i < len(args) else None
            provenance = self.ENTRYPOINT_KRIYA_COMMAND
        else:
            return None
        if not effective:
            provenance = self.ENTRYPOINT_UNKNOWN
        relative = (effective or "").replace(".", "/")
        simple, package = (effective or "").rsplit(".", 1)[-1], (effective or "").rpartition(".")[0]
        declared = bool(effective) and any(
            source.endswith(f"/{relative}.java") or source == f"{relative}.java"
            or self._source_declares(source, package, simple)
            for source in self._java_sources())
        compiled = bool(effective) and self._compiled_class_exists(f"{relative}.class")
        return {"requested_entrypoint": requested, "effective_entrypoint": effective,
                "effective_entrypoint_provenance": provenance,
                "candidate_config_source": "pom.xml" if provenance == self.ENTRYPOINT_CANDIDATE_BUILD_CONFIG else None,
                "candidate_config_key": config_key if provenance == self.ENTRYPOINT_CANDIDATE_BUILD_CONFIG else None,
                "source_declares_entrypoint": declared, "compiled_artifact_exists": compiled,
                "command": list(command)}

    def _compiled_class_exists(self, class_file: str) -> bool:
        """Whether any module's target/classes holds ``class_file`` (the
        fresh D3 build output; VCS, Kriya state and other build trees skipped)."""
        for directory, dirnames, _ in os.walk(self.workspace_path):
            if os.path.isfile(os.path.join(directory, "target", "classes", class_file)):
                return True
            dirnames[:] = [d for d in dirnames if d not in (".git", ".kriya", "target", "node_modules")]
        return False

    def _source_declares(self, source: str, package: str, simple: str) -> bool:
        try:
            with open(os.path.join(self.workspace_path, source), encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            return False
        declares_package = (re.search(rf"^\s*package\s+{re.escape(package)}\s*;", text, re.M) is not None
                            if package else re.search(r"^\s*package\s", text, re.M) is None)
        return declares_package and re.search(
            rf"\b(class|record|enum|interface)\s+{re.escape(simple)}\b", text) is not None

    def _runtime_needs_compiled_classes(self, command: List[str]) -> bool:
        """D3: a runtime command that consumes this Maven project's compiled
        classes - any Maven invocation, or a JVM launched on target/classes."""
        if not command or not os.path.isfile(os.path.join(self.workspace_path, "pom.xml")):
            return False
        tool = os.path.basename(command[0])
        return tool in ("mvn", "mvnw") or (tool == "java" and any("target/classes" in arg for arg in command[1:]))

    def _runtime_needs_gradle_classes(self, command: List[str]) -> bool:
        """OI-142 (owner O1): a JVM launched on this Gradle project's compiled classes (``build/classes/...``) consumes build output. Before
        the per-gate views it found whatever an earlier compile gate left in the shared worktree; the view holds none of it, so the
        classes are established from the CURRENT source exactly as D3 does for Maven. A Gradle invocation itself (``gradle run``,
        ``test``) builds what it needs and needs no preparation."""
        if not command or os.path.basename(command[0]) != "java" or not GRADLE.detects(self.workspace_path):
            return False
        return any("build/classes" in argument for argument in command[1:])

    def _java_sources(self) -> List[str]:
        """Every .java source of the project, workspace-relative (build output,
        VCS and Kriya state excluded)."""
        return JAVA.source_files(self.workspace_path)

    def _prepare_runtime(self, commands: List[List[str]]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """D3 (KNOW-A 2026-10-01): a runtime verification establishes its own
        prerequisites from the CURRENT source, never from build output an
        earlier work unit left behind. Each work unit resets the sandbox with
        `git clean -fd`, which deletes an untracked target/ (and keeps an
        ignored one, whose classes may then be stale), and a runtime command
        such as `mvn exec:java` builds nothing itself. So before a command
        that consumes the compiled classes of a Maven project runs, the
        existing compile gate (`mvn clean compile`, its own bounded
        acquisition, within the run's root deadline) rebuilds them; whether
        the command itself says `compile` does not matter. Other stacks need
        no preparation here (an interpreted Python run has none; a raw javac
        run compiles in its own command). Returns None when ready, else the
        runtime result that stops verification before anything runs, plus the
        prerequisite that ran (None when the command needs none)."""
        maven = any(self._runtime_needs_compiled_classes(c) for c in commands)
        if not maven and not any(self._runtime_needs_gradle_classes(c) for c in commands):
            return None, None
        build = "mvn clean compile" if maven else "gradle compileJava"
        if self.stack != "java":
            # A pom.xml is present, and _detect_stack checks it first: this is a
            # Java project even when the validator was built before it existed.
            self.stack = self._detect_stack()
            self._resolve_toolchain_identity()
        prepared = self.run_compile_check(self._java_sources() or ["pom.xml" if maven else "build.gradle"], deadline=self._run_deadline(), whole_build=True)
        if prepared["success"]:
            return None, f"{build} (current source): PASSED"
        return {"success": False, "timed_out": False, "returncode": None, "prerequisite_failed": True,
                "output": (f"{self.RUNTIME_PREREQUISITE_FAILED}: the application could not be built from the "
                           f"current source before runtime verification ({build}); nothing was run.\n\n"
                           f"{prepared['output']}")}, f"{build} (current source): FAILED"

    def guard_command_against_view(self, argv: List[str], cwd: str) -> None:
        """No silent path back to the shared worktree (kriya/tools/gate_view.py::guard_against_origin): while a view is open, a command - or the
        working directory - naming the origin tree is refused, typed, whoever launches it (a gate's command, or a managed service's)."""
        if self._gate_view is not None:
            guard_against_origin(self._gate_view, argv, cwd)

    def view_command_refusal(self, argv: List[str], cwd: str) -> Optional[str]:
        """The refusal text when a command for the open view names the origin tree (``guard_command_against_view`` as a value, for a caller that
        reports instead of raising); None when it does not. Any other view failure still raises."""
        try:
            self.guard_command_against_view(argv, cwd)
        except GateViewError as refusal:
            if refusal.reason_code != GATE_VIEW_PATH_CONFUSION:
                raise
            return str(refusal)
        return None

    @_verification_gate(RUNTIME_VERIFICATION_GATE)
    def contained_maven_build(self, argv: List[str], timeout: int) -> Dict[str, Any]:
        """D2 S4: a Maven build a runtime-verification step needs (``mvn package`` for the artifact a command launches) run through THIS validator's
        contained Maven path - the registry-scoped acquisition and offline execution every compile and test gate gets - instead of as a host process.
        ``argv`` is ``["mvn", ...]``; the project's own wrapper is never run (it would download a project-chosen Maven distribution). A gate like any
        other process-starting validator method (OI-142): inside the preparation's verification session it shares that session's view, and the build's
        output roots are registered as the gate's own."""
        if not argv or os.path.basename(argv[0]) != "mvn":
            raise ValueError(f"contained_maven_build runs `mvn` only, not {argv[:1]!r}")
        return self._run_maven_cmd(list(argv[1:]), cwd=self.workspace_path, timeout=timeout, deadline=self._run_deadline())

    def _run_runtime_step(self, command: List[str], timeout: int,
                          stdin_payload: Optional[str] = None) -> Dict[str, Any]:
        """D2 (2026-10-01): a runtime-verification command. A Maven
        invocation gets the same bounded, registry-scoped dependency/plugin
        acquisition as the compile and test gates (_run_maven_cmd; host mode:
        byte-for-byte pass-through), within the run's root generation
        deadline; anything else runs as is."""
        if command and os.path.basename(command[0]) == "mvn":
            return self._run_maven_cmd(list(command[1:]), cwd=self.workspace_path, timeout=timeout,
                                       stdin_payload=stdin_payload, deadline=self._run_deadline(),
                                       tooling_only=True)
        return self._run_cmd_with_timeout(command, cwd=self.workspace_path, timeout=timeout,
                                          stdin_payload=stdin_payload)

    def _run_deadline(self) -> Optional[float]:
        """The run's root generation deadline (PROVIDER-CONTRACT-001A), if any."""
        from kriya.control.run_coordinator import claim_run_generation_clock

        budget = self.autonomy_cfg.generation_time_budget_seconds
        started = claim_run_generation_clock()
        return started + budget if started is not None and budget is not None else None

    @_verification_gate(RUNTIME_VERIFICATION_GATE)
    def run_app_sequence(
        self, commands: List[List[str]], timeout: int = 90, stdin_payload: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Runs an ORDERED sequence of already-resolved commands, one after another, in the
        same workspace directory - so state one command creates (a written file, a database)
        persists for the next. Some goals can only be verified this way: a goal like "add an
        item, then list items" is unobservable from a single invocation, since a CLI's
        no-argument entrypoint can only ever print help/usage - confirmed live as a real,
        previously-unnoticed Runtime Verification Gate failure mode: judge() inferring a
        single no-argument command for a goal that actually needed two sequential invocations
        made every attempt fail with "only shows the help message", which then got
        misread as a code bug (wasting the entire retry budget) when the generated code was
        actually correct the whole time.

        Every command in the sequence runs regardless of an earlier step's exit code, so a
        later step's output is still available as evidence for the grader even if an earlier
        one failed for an unrelated reason - except a timeout, which stops the sequence
        immediately (a hung process means continuing serves no purpose). Each command gets
        its own timeout budget, not a shared one.

        stdin_payload (Runtime Verification Contract, PRV-06, 2026-08-29): applied ONLY to
        the LAST command - the one that actually exercises the application's behavior in
        every real sequence this codebase produces (an "add an item, then list items"-style
        multi-command sequence's own earlier steps are themselves separate app invocations
        already fully specified by the judge's own literal argv, not something this
        parameter is meant to feed). Every OTHER command in the sequence still gets stdin
        explicitly closed (ProcessController's own new default), never left open - the
        difference this parameter makes is only whether the LAST command receives a real
        payload instead of immediate EOF."""
        if not commands:
            return {"success": False, "timed_out": False, "returncode": None, "output": "No run commands provided."}

        commands, install_error = self._substitute_python_interpreter(commands)
        if install_error:
            return {"success": False, "timed_out": False, "returncode": None, "output": install_error,
                    **self._python_environment_result_fields()}
        not_ready, prerequisite = self._prepare_runtime(commands)
        if not_ready is not None:
            return not_ready

        output_parts = [f"=== Runtime prerequisite: {prerequisite} ==="] if prerequisite else []
        entrypoint: Optional[Dict[str, Any]] = None
        steps = []
        sequence_toolchain: Dict[str, Any] = {}
        overall_success = True
        any_timed_out = False
        last_returncode = None
        for i, command in enumerate(commands, 1):
            # Raw Java runtime verification compiles into an isolated class
            # root. javac requires the -d destination to exist; create only
            # that explicitly named workspace-relative directory here rather
            # than adding a shell-specific `mkdir` command to the portable
            # argv sequence.
            if command and os.path.basename(command[0]) == "javac" and "-d" in command:
                destination_index = command.index("-d") + 1
                if destination_index < len(command):
                    destination = command[destination_index]
                    if not os.path.isabs(destination):
                        destination_path = os.path.join(self.workspace_path, destination)
                        # Symlink-safe containment (kriya/policy/filesystem.py's
                        # is_within_scope) - a bare os.path.abspath/commonpath
                        # check has no symlink resolution and reopens exactly
                        # the sibling-prefix/symlink bypass that primitive was
                        # built to close.
                        scope = make_workspace_scope(self.workspace_path)
                        if is_within_scope(scope, destination_path):
                            os.makedirs(destination_path, exist_ok=True)
            step_label = f"=== Step {i}/{len(commands)}: {' '.join(command)} ==="
            try:
                res = self._run_runtime_step(
                    command, timeout, stdin_payload=stdin_payload if i == len(commands) else None,
                )
            except Exception as e:
                output_parts.append(f"{step_label}\nFailed to execute: {e}")
                steps.append({
                    "command": list(command), "exit_code": None, "stdout": "",
                    "stderr": f"Failed to execute: {e}", "timed_out": False,
                })
                overall_success = False
                last_returncode = None
                break
            if res.get("target_started") is False:
                # REPLAY-CONTAINED-NOT-STARTED-001: the containment backend reports that the target never started (its exec failed). The host spawn failure above is the same fact and
                # has the same representation: no exit code, not timed out, and the sequence stops - a status the launcher itself answered is not the command's.
                note = infrastructure_diagnostic_line(res.get("infrastructure_diagnostic"))
                never_started = f"Failed to execute: the contained command did not start\n{res['stderr']}".rstrip() + (f"\n{note}" if note else "")
                output_parts.append(f"{step_label}\n{never_started}")
                steps.append({
                    "command": list(command), "exit_code": None, "stdout": res["stdout"],
                    "stderr": never_started, "timed_out": False, "target_started": False, **execution_evidence(res),
                })
                overall_success = False
                last_returncode = None
                break
            output_parts.append(f"{step_label}\n{res['stdout']}\n{res['stderr']}")
            steps.append({
                "command": list(command), "exit_code": res["returncode"],
                "stdout": res["stdout"], "stderr": res["stderr"],
                "timed_out": res["timeout"], **execution_evidence(res),
                # PRD-025: capture truncation travels with the step it came
                # from; absent when nothing was lost.
                **{
                    key: res[key] for key in ("stdout_lost_chars", "stderr_lost_chars")
                    if res.get(key)
                },
            })
            sequence_toolchain = execution_evidence(res) or sequence_toolchain
            last_returncode = res["returncode"]
            if res["timeout"]:
                any_timed_out = True
                overall_success = False
                break
            if res["returncode"] != 0:
                overall_success = False
                # D4: diagnose on the fresh build, before anything cleans it.
                entrypoint = entrypoint or self.diagnose_runtime_entrypoint(command)

        return {
            "success": overall_success and not any_timed_out,
            "timed_out": any_timed_out,
            "returncode": last_returncode,
            "output": "\n\n".join(output_parts),
            "steps": steps,
            "runtime_prerequisite": prerequisite,
            "entrypoint_diagnosis": entrypoint,
            **sequence_toolchain,
        }


_JAVA_VERSION_PATTERN = re.compile(r'version\s+"?(\d+)(?:\.\d+)*"?')
_MVN_JAVA_VERSION_PATTERN = re.compile(r"Java version:\s*(\d+)(?:\.\d+)*")


def check_java_toolchain() -> Dict[str, Any]:
    """Resolves the actual JDK major version 'java' and 'mvn' will each invoke -
    not always the same JVM. Some Maven installs (e.g. Homebrew's) set their own
    JAVA_HOME independently of whatever 'java' on PATH resolves to, so a machine
    can have a working, version-appropriate 'java' while 'mvn' silently builds
    and runs against a completely different major version. Confirmed live as a
    real, silent failure mode during golden-use-case validation: a JVM flag
    correct for the JDK a manual 'java -version' check found (Temurin 17.0.10)
    was a fatal VM-startup error under the JDK 'mvn' itself actually resolved
    (Homebrew's, silently upgraded to 26 - JDK 24+ removed the Security Manager
    entirely, so a flag that used to just be advisory became fatal). Returns
    found/version for each tool (None if not on PATH or unparseable) plus
    'mismatch' when both are found and their major versions differ.

    D2 S4: both probes run in a Kriya-created EMPTY directory, never in the process's inherited cwd. That cwd is the target repository
    whenever Kriya is started inside it, and ``mvn -version`` loads the project's ``.mvn/jvm.config`` (and ``maven.config``) from it - a project
    ``-javaagent:`` there ran as host code during a toolchain probe (MEASURED 2026-10-25). The probes read no project input, so they are
    host infrastructure, not a workload; the operator's own environment (MAVEN_OPTS, JAVA_TOOL_OPTIONS, PATH) still applies.

    TOOLCHAIN-HOST-PROBE-AUTHORITY-001 (owner ruling 2026-11-12): a HOST diagnostic. Its one consumer is ``kriya doctor``. It decides nothing about a
    run: project-controlled execution is contained, and the JDK a candidate runs under is ``kriya.tools.toolchain_identity``'s decision. No workflow
    module may call it (tests/test_toolchain_host_probe_authority_001.py)."""
    result: Dict[str, Any] = {
        "java_found": False,
        "java_version": None,
        "mvn_found": False,
        "mvn_java_version": None,
        "mismatch": False,
    }
    with tempfile.TemporaryDirectory(prefix="kriya-toolchain-probe-") as probe_cwd:
        if shutil.which("java"):
            try:
                proc = subprocess.run(["java", "-version"], capture_output=True, text=True, timeout=5, cwd=probe_cwd)
                m = _JAVA_VERSION_PATTERN.search(proc.stdout + proc.stderr)
                if m:
                    result["java_found"] = True
                    result["java_version"] = m.group(1)
            except Exception as e:
                logger.debug(f"Failed to resolve 'java -version': {e}")

        if shutil.which("mvn"):
            try:
                proc = subprocess.run(["mvn", "-version"], capture_output=True, text=True, timeout=10, cwd=probe_cwd)
                m = _MVN_JAVA_VERSION_PATTERN.search(proc.stdout + proc.stderr)
                if m:
                    result["mvn_found"] = True
                    result["mvn_java_version"] = m.group(1)
            except Exception as e:
                logger.debug(f"Failed to resolve 'mvn -version': {e}")

    if result["java_version"] and result["mvn_java_version"] and result["java_version"] != result["mvn_java_version"]:
        result["mismatch"] = True

    return result

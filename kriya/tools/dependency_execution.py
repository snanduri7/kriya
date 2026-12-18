"""SEC-001-P6: the approved two-phase dependency-execution concept -
`controlled acquisition -> cache -> network-denied execution` - implemented
for Maven and Python, sufficient to support contained real builds under
`OCIContainmentBackend` without ever needing network access at the point
untrusted repo content (a pom.xml's plugins, a package's build backend) is
actually built/run.

Deliberately modular and thin: this module ONLY constructs the right
commands and `ContainmentProfile`s and runs them through the existing
`ProcessController`/`ContainmentBackend` machinery (kriya/tools/process.py,
kriya/tools/containment.py) - it is not a package manager, and it does not
duplicate any containment/execution logic already owned by those modules
(Invariant 14).

Two phases, always:
1. ACQUISITION - network=UNRESTRICTED (the one place this module allows
   network access at all), still UNTRUSTED_EXECUTION and still routed
   through the SAME containment backend as everything else (filesystem/
   process controls stay in force even while fetching) - because parsing
   a hostile repo's own pom.xml/build backend during dependency resolution
   already runs SOME of that repo's own code (Maven plugins declared in
   the pom, a Python sdist's build_backend hook), this phase is never
   "trusted", only "network-permitted".
2. EXECUTION - network=DENIED, using ONLY what acquisition already cached.
   A missing dependency/plugin here produces deterministic, typed evidence
   (`DependencyExecutionOutcome.offline_failure_kind`) rather than an
   unrestricted network fallback - the caller decides whether to re-run
   acquisition, this module never does so silently.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shlex
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from kriya.config.environment import KRIYA_DIRECTORY_NAME, toolchain, user_home
from kriya.platform.filesystem_semantics import PathRelation, path_relation
from kriya.tools.containment import ContainmentBackend, ContainmentProfile, NetworkAuthority, TrustClass
from kriya.tools.containment_oci import (
    CONTAINER_WORKSPACE_MOUNT,
    MAVEN_CACHE_MOUNT,
    PIP_CACHE_MOUNT,
    finalize_registry_acquisition_result,
)
from kriya.tools.process import ProcessController, ProcessResult


class OfflineFailureKind(str, Enum):
    """Distinguishes WHY an offline execution failed - deterministic
    evidence a caller (validate.py's retry loop, a future workflow-layer
    consumer) can act on, never silently swallowed into a generic
    command-failed result."""

    # Maven/pip's own offline-mode error text indicates a dependency or
    # plugin that acquisition did not fetch - re-running acquisition (with
    # network) is the controlled, evidence-driven next step.
    MISSING_DEPENDENCY = "missing_dependency"
    # The command failed for a reason that has nothing to do with offline
    # mode/missing dependencies (a real compile error, a failing test,
    # etc.) - reacquisition would not help.
    ORDINARY_FAILURE = "ordinary_failure"


@dataclass(frozen=True)
class DependencyExecutionOutcome:
    result: ProcessResult
    offline_failure_kind: Optional[OfflineFailureKind]

    @property
    def succeeded(self) -> bool:
        return self.result.returncode == 0 and not self.result.timeout


_MAVEN_OFFLINE_MISSING_RE = re.compile(
    r"in offline mode|was cached in the local repository, resolution will not be reattempted"
    r"|Cannot access central"
    # D2: a plugin prefix (e.g. `exec`) resolves only from plugin metadata,
    # which an offline run cannot fetch (measured: `mvn ... exec:exec`).
    r"|No plugin found for prefix",
    re.IGNORECASE,
)
_PIP_OFFLINE_MISSING_RE = re.compile(
    r"Could not find a version that satisfies the requirement"
    r"|No matching distribution found"
    r"|WARNING: Retrying.*after connection broken",
    re.IGNORECASE,
)


# W2-16a (Step 3): Maven reports a located POM-model problem in a line that QUOTES the candidate's own value (a packaging, a module name, an id, a coordinate, the text around a
# parser fault). Resolution-looking words inside such a line are the candidate's text, not Maven's report that a dependency could not be obtained, so they are no evidence for
# the resolution / acquisition decisions (MEASURED: a packaging of "... in offline mode" made `_run_maven_cmd` run a registry acquisition and write the
# `MAVEN_ACQUISITION_INCOMPLETE:` marker, which the POM-validate classifier then trusted). CLOSED table of the measured Maven openings, anchored at the start of a Maven
# `[ERROR]`/`[FATAL]`/`[WARNING]` line (the level marker repeats and is indented; Maven reports a validation WARNING for e.g. an invalid `<scope>` in the same quoted-field shape); an opening not listed here keeps the line in the decision view (fail closed). Maven's own resolution
# openings (`Non-resolvable ... POM`, `Unresolveable build extension`, `Plugin ... could not be resolved`, `Failed to execute goal`, ...) are deliberately NOT in it, and
# neither is a generic `Internal error:`.
# The one Internal-error form that is in it (MEASURED, Maven 3.9.16, `<modelVersion>` that is not a number): Maven's model validator parses each dot-separated segment with
# `Long.valueOf`, and the failure is printed three times with the candidate's segment quoted by the JDK's own `NumberFormatException: For input string: "<value>"` template -
# as `[ERROR] Internal error: ...`, as `org.apache.maven.InternalErrorException: Internal error: ...` and as `Caused by: ...`. Only that exception class and message template is
# listed (the value between the quotes is the candidate's); an Internal error of any other exception, or at another level, stays in the view.
_MAVEN_NUMBER_FORMAT_ECHO = r'java\.lang\.NumberFormatException: For input string: "'
_MAVEN_MODEL_PROBLEM_WRAPPER_RE = re.compile(
    r"^(?:\[(?:ERROR|FATAL|WARNING)\][ \t]*)+(?:"
    r"Unknown packaging: |Child module |"
    r"'[A-Za-z][\w.\[\]:\-]*' (?:with value|for) |"
    r"The project .* \(.+\) has \d+ errors?$|"
    r"(?:Malformed|Non-parseable) POM )"
    r"|^(?:\[(?:ERROR|FATAL)\][ \t]*)+Internal error: " + _MAVEN_NUMBER_FORMAT_ECHO
    + r"|^org\.apache\.maven\.InternalErrorException: Internal error: " + _MAVEN_NUMBER_FORMAT_ECHO
    + r"|^Caused by: " + _MAVEN_NUMBER_FORMAT_ECHO
)


def maven_resolution_decision_view(output: str) -> str:
    """The text VIEW the Maven resolution / acquisition decisions read: ``output`` without the lines of ``_MAVEN_MODEL_PROBLEM_WRAPPER_RE``. It only drops lines for those
    decisions; the captured output is the caller's to preserve and is never replaced by this view. Known residual (fail closed): a candidate value that itself contains a newline
    can place a forged ``[ERROR] Non-resolvable ...`` line in the view, which is a stop, never a pass or a conviction."""
    return "\n".join(line for line in output.splitlines() if not _MAVEN_MODEL_PROBLEM_WRAPPER_RE.match(line))


# Step-3 residuals (owner decision A): a non-numeric `<modelVersion>` aborts Maven while it reads the model, with `[ERROR] Internal error: java.lang.NumberFormatException: For input
# string: "<value>"` as the first diagnostic (MEASURED, real Maven 3.9.16). Nothing after that opening is a resolution or a model-problem report Maven made about anything else, so
# the recognised opening is a typed STOP before any resolution / model-problem scan: the candidate's wording can neither start an acquisition nor decide a conviction. A forged opening can
# at worst cause that STOP. Only this exact NumberFormatException template (ERROR/FATAL level) is recognised; a generic `Internal error:` is not.
_MAVEN_MODEL_READ_ABORT_RE = re.compile(r"^(?:\[(?:ERROR|FATAL)\][ \t]*)+Internal error: " + _MAVEN_NUMBER_FORMAT_ECHO, re.MULTILINE)


def maven_model_read_abort(combined_output: str) -> bool:
    """True when Maven's output opens with the measured modelVersion model-read abort (see above)."""
    return bool(_MAVEN_MODEL_READ_ABORT_RE.search(combined_output))


# Step-3 residuals (owner decision B-prime): the fields whose raw value Maven prints inside a message and where a LINE BREAK in the value let the rest of the value stand as a line of its own,
# forging a resolution line (MEASURED, real Maven 3.9.16, WAVE2_STEP3_RESIDUALS_2026-10-29: acquisition + offline retry + the Kriya marker in each). An exact, evidence-driven table -
# NOT "every non-free-text leaf": `description`, `name`, plugin configuration and every other element are not in it, and neither are the positions Maven does not echo in that form
# (a self-referencing dependency's scope, the unrecognised / duplicated tag snippets). `modelVersion` is owned by the abort recognition above, not by this table. Paths are relative to
# `<project>` and name direct children, so a `<parent>` or `<dependencyManagement>` value is never confused with the project's own.
MAVEN_NEWLINE_ECHO_FIELDS: Mapping[str, Sequence[str]] = {
    "packaging": ("packaging",),
    "module": ("modules", "module"),
    "artifactId": ("artifactId",),
    "groupId": ("groupId",),
    "dependency.groupId": ("dependencies", "dependency", "groupId"),
    "dependency.artifactId": ("dependencies", "dependency", "artifactId"),
    "dependency.scope": ("dependencies", "dependency", "scope"),
}
# Every character `str.splitlines()` (the decision view's splitter) treats as a line boundary, not only "\n": a value cannot start a forged line in the view unless it holds one of these.
_LINE_BREAK_CHARS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
_MAX_MODEL_POMS = 256


@dataclass(frozen=True)
class MavenModelTextAssessment:
    """What the candidate's own POMs say about whether Maven's combined text can be attributed. It is only a precondition for TEXT-derived decisions, never a verdict on the POM:
    ``contaminated`` names the reason when a measured echo field holds a line break or the POM set could not be read; ``malformed_poms`` lists POMs that are not well-formed XML (Maven
    stops at them before resolving anything, so they never justify an acquisition, and their conviction stays with its existing owner)."""

    contaminated: Optional[str] = None
    malformed_poms: Sequence[str] = ()

    @property
    def withhold_acquisition(self) -> bool:
        return self.contaminated is not None or bool(self.malformed_poms)

    @property
    def text_untrustworthy(self) -> Optional[str]:
        """Why NO source authority may be drawn from Maven's text (the compile classifier's question): a contaminated POM set, or a POM that is not well-formed XML (Maven stopped there, so a
        located compiler diagnostic in its output cannot be Maven's). The XML defect itself stays with its existing owner."""
        if self.contaminated is not None:
            return self.contaminated
        return f"not well-formed XML: {', '.join(self.malformed_poms)}" if self.malformed_poms else None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _field_values(project: ET.Element, path: Sequence[str]) -> List[str]:
    nodes = [project]
    for name in path:
        nodes = [child for node in nodes for child in node if _local_name(child.tag) == name]
    return ["".join(node.itertext()) for node in nodes]


def maven_model_text_assessment(workspace_root: str, *, goals: Sequence[str] = ()) -> MavenModelTextAssessment:
    """Assess the exact POM set a Maven invocation in ``workspace_root`` reads: the root ``pom.xml`` and, transitively, the POM of every ``<module>`` it declares that exists inside the
    mounted workspace (a module outside it cannot be read by a contained Maven; a missing one contributes nothing). Fails closed (contaminated) for anything that stops the boolean from being
    derived: an unreadable file, an unexpected parse failure, more than ``_MAX_MODEL_POMS`` POMs, or an invocation that selects another POM with ``-f`` / ``--file``. A POM that is simply not
    well-formed XML is recorded in ``malformed_poms`` instead of contaminating (see MavenModelTextAssessment)."""
    if any(goal in ("-f", "--file") or goal.startswith("--file=") for goal in goals):
        return MavenModelTextAssessment(contaminated="the Maven invocation selects a POM file with -f/--file, so the POM set is not the workspace root's")
    root = os.path.realpath(workspace_root)
    root_pom = os.path.join(root, "pom.xml")
    if not os.path.isfile(root_pom):
        return MavenModelTextAssessment()
    seen: set = set()
    malformed: List[str] = []
    queue = [root_pom]
    while queue:
        real = os.path.realpath(queue.pop())
        if real in seen:
            continue
        seen.add(real)
        rel = os.path.relpath(real, root)
        if len(seen) > _MAX_MODEL_POMS:
            return MavenModelTextAssessment(contaminated=f"more than {_MAX_MODEL_POMS} POMs in the module graph", malformed_poms=tuple(malformed))
        try:
            project = ET.parse(real).getroot()
        except ET.ParseError:
            malformed.append(rel)
            continue
        except Exception as error:  # noqa: BLE001 - any other failure means the boolean cannot be derived: fail closed, never "clean"
            return MavenModelTextAssessment(contaminated=f"POM {rel} could not be read ({type(error).__name__})", malformed_poms=tuple(malformed))
        for name, path in MAVEN_NEWLINE_ECHO_FIELDS.items():
            if any(_LINE_BREAK_CHARS & set(value) for value in _field_values(project, path)):
                return MavenModelTextAssessment(contaminated=f"<{name}> in {rel} contains a line break", malformed_poms=tuple(malformed))
        for module in _field_values(project, MAVEN_NEWLINE_ECHO_FIELDS["module"]):
            target = os.path.realpath(os.path.join(os.path.dirname(real), module.strip()))
            if not os.path.exists(target):
                continue                                    # a module that does not exist contributes no POM (Maven reports the missing module itself)
            if path_relation(root, target) is not PathRelation.WITHIN:
                # An existing POM outside the mounted workspace (or whose filesystem identity cannot be established): a contained Maven cannot read it, but this assessment cannot prove that for the run it
                # describes, and it must not claim a complete POM set. By filesystem identity (kriya.platform), never a lexical prefix.
                return MavenModelTextAssessment(contaminated=f"module {module.strip()!r} in {rel} resolves outside the workspace, so the POM set cannot be assessed completely",
                                                malformed_poms=tuple(malformed))
            queue.append(os.path.join(target, "pom.xml") if os.path.isdir(target) else target)
    return MavenModelTextAssessment(malformed_poms=tuple(malformed))


def classify_maven_offline_failure_text(combined_output: str) -> OfflineFailureKind:
    """The text-only half of `_classify_maven_offline_failure`, factored
    out (SEC-001-P6 Stage 2, 2026-09-11) so a caller with its own
    dict-shaped result (kriya/tools/validate.py's `_run_cmd_with_timeout`,
    which predates - and is not itself migrated onto -
    `kriya.tools.process.ProcessResult`) can reuse the SAME real,
    empirically-verified Maven offline-error patterns instead of
    duplicating the regex. Callers decide success/failure themselves first
    (this function only classifies WHY a known failure happened)."""
    if maven_model_read_abort(combined_output):
        return OfflineFailureKind.ORDINARY_FAILURE   # a modelVersion abort: nothing was resolved, so nothing is missing (see _MAVEN_MODEL_READ_ABORT_RE)
    if _MAVEN_OFFLINE_MISSING_RE.search(maven_resolution_decision_view(combined_output)):
        return OfflineFailureKind.MISSING_DEPENDENCY
    return OfflineFailureKind.ORDINARY_FAILURE


# --- Gradle (GRADLE-WRAPPER-CONTAINMENT-001) ---------------------------------------
#
# Typed environment reason codes a Gradle gate result may carry
# (``environment_reason_code``): the verification tool could not start, so
# nothing about the candidate was observed - never a code failure.
GRADLE_DISTRIBUTION_UNAVAILABLE = "GRADLE_DISTRIBUTION_UNAVAILABLE"
# FINITE-START-FACT-UNCONSUMED-001: the contained Gradle launcher itself (the project's `./gradlew`, or `gradle`) never started - the backend's typed never-started fact, never an exit status or text.
GRADLE_INVOCATION_FAILED = "GRADLE_INVOCATION_FAILED"
# VERIFICATION-UNIT-ENV-FALLBACK-001 (BACKEND-FINAL-CLOSURE-005): the Python
# gate's twin - the project's required verification environment (its
# .kriya/venv) could not be created, so no interpreter may produce an
# authoritative verdict for the workspace; never a substitute interpreter.
PYTHON_ENVIRONMENT_UNAVAILABLE = "PYTHON_ENVIRONMENT_UNAVAILABLE"
# F7 (Wave-1 closure delta; owner decision): the Maven POM-validation gate's twins. The invariant is `no trustworthy validator verdict -> no candidate conviction`:
# `pom_semantic_validation` is reserved for a Maven that RAN and rejected the POM with trustworthy model diagnostics; every other failure to obtain a verdict is an
# environment outcome (`environment_reason_code`), raised as the existing `verification_infrastructure_failure`.
MAVEN_INVOCATION_FAILED = "MAVEN_INVOCATION_FAILED"                        # `mvn` could not be started (missing / not executable / spawn OSError)
MAVEN_VALIDATE_TIMED_OUT = "MAVEN_VALIDATE_TIMED_OUT"                      # started, did not finish within its bound
MAVEN_VALIDATE_TERMINATED = "MAVEN_VALIDATE_TERMINATED"                    # killed by a signal without a verdict (not our timeout)
MAVEN_VALIDATE_RESOLUTION_UNVERIFIED = "MAVEN_VALIDATE_RESOLUTION_UNVERIFIED"  # parent / plugin / dependency resolution or transfer failed: no trustworthy POM verdict
MAVEN_VALIDATE_NO_DIAGNOSTICS = "MAVEN_VALIDATE_NO_DIAGNOSTICS"            # non-zero exit with no interpretable POM-model diagnostics
MAVEN_VALIDATE_OPERATOR_CONFIG_INVALID = "MAVEN_VALIDATE_OPERATOR_CONFIG_INVALID"  # Maven refused its OWN configuration (settings / toolchains) before it read the POM
MAVEN_VALIDATE_MODEL_TEXT_CONTAMINATED = "MAVEN_VALIDATE_MODEL_TEXT_CONTAMINATED"  # a candidate field Maven echoes holds a line break: Maven's text cannot be attributed, so no text-derived verdict
# F9 (Wave-2; owner decision D6): the compile gate's twins of the same invariant - no compile path returns PASS unless a trustworthy compiler established it. A compile
# adapter that met an exception or an uninterpretable result observed nothing about the candidate: an environment outcome, never a PASS and never a candidate conviction.
MAVEN_COMPILE_INDETERMINATE = "MAVEN_COMPILE_INDETERMINATE"                # the Maven compile step raised, or its result could not be interpreted
GRADLE_COMPILE_INDETERMINATE = "GRADLE_COMPILE_INDETERMINATE"              # the Gradle compile step raised, or its result could not be interpreted
# Slice F (COMPILE-GATE-CONVICTION-WITHOUT-VERDICT-001; owner decision 2026-10-28): source compilation is convicted ONLY from a positively located compiler diagnostic
# (see classify_compile_failure). A build tool that ran, failed and left no such diagnostic observed nothing about the candidate source. Compile-specific names: the
# MAVEN_VALIDATE_* codes describe the POM-validation gate and keep their own semantics (W2-16 is separate).
MAVEN_COMPILE_TIMED_OUT = "MAVEN_COMPILE_TIMED_OUT"                        # started, did not finish within its bound
GRADLE_COMPILE_TIMED_OUT = "GRADLE_COMPILE_TIMED_OUT"
MAVEN_COMPILE_TERMINATED = "MAVEN_COMPILE_TERMINATED"                      # killed by a signal (host: no exit status; contained: a 128+signal exit such as 137) with no located diagnostic
GRADLE_COMPILE_TERMINATED = "GRADLE_COMPILE_TERMINATED"
MAVEN_COMPILE_OPERATOR_CONFIG_INVALID = "MAVEN_COMPILE_OPERATOR_CONFIG_INVALID"  # Maven refused its OWN configuration (settings / toolchains), a document the candidate did not write
MAVEN_COMPILE_RESOLUTION_UNVERIFIED = "MAVEN_COMPILE_RESOLUTION_UNVERIFIED"      # dependency / plugin resolution, acquisition or transfer failed: ownership of the failure is NOT inferred from text
GRADLE_COMPILE_RESOLUTION_UNVERIFIED = "GRADLE_COMPILE_RESOLUTION_UNVERIFIED"
MAVEN_COMPILE_NO_DIAGNOSTICS = "MAVEN_COMPILE_NO_DIAGNOSTICS"              # non-zero exit with no located source diagnostic (empty output, a bare summary, unrelated text)
MAVEN_COMPILE_MODEL_TEXT_CONTAMINATED = "MAVEN_COMPILE_MODEL_TEXT_CONTAMINATED"  # the candidate's POM set makes Maven's text unattributable: a located "diagnostic" in it may be the candidate's own line
GRADLE_COMPILE_NO_DIAGNOSTICS = "GRADLE_COMPILE_NO_DIAGNOSTICS"
# COMPILE-GATE-RAW-JAVAC-CONVICTION-WITHOUT-VERDICT-001 (owner decision 2026-10-28): the raw-javac fallback's twins of the same invariant. javac has no resolution phase; its only
# source evidence is a diagnostic located at one of the exact source paths it was given (see classify_javac_failure). Compile-specific names: no Maven / Gradle code is reused.
JAVAC_INVOCATION_FAILED = "JAVAC_INVOCATION_FAILED"                        # `javac` could not be started (the backend's never-started fact, or a spawn OSError)
JAVAC_COMPILE_INDETERMINATE = "JAVAC_COMPILE_INDETERMINATE"                # the process result could not be interpreted (no integer return code, no stderr text)
JAVAC_COMPILE_TIMED_OUT = "JAVAC_COMPILE_TIMED_OUT"                        # started, did not finish within its bound, and printed no located diagnostic
JAVAC_COMPILE_TERMINATED = "JAVAC_COMPILE_TERMINATED"                      # killed by a signal (host: no exit status; contained: a 128+signal exit such as 137) with no located diagnostic
JAVAC_COMPILE_NO_DIAGNOSTICS = "JAVAC_COMPILE_NO_DIAGNOSTICS"              # non-zero exit with no located diagnostic (empty output, a usage error, a JVM that did not start)
COMPILE_NO_VERDICT_CODES = frozenset({
    MAVEN_COMPILE_TIMED_OUT, GRADLE_COMPILE_TIMED_OUT, MAVEN_COMPILE_TERMINATED, GRADLE_COMPILE_TERMINATED, MAVEN_COMPILE_OPERATOR_CONFIG_INVALID,
    MAVEN_COMPILE_RESOLUTION_UNVERIFIED, GRADLE_COMPILE_RESOLUTION_UNVERIFIED, MAVEN_COMPILE_NO_DIAGNOSTICS, GRADLE_COMPILE_NO_DIAGNOSTICS,
    MAVEN_COMPILE_MODEL_TEXT_CONTAMINATED, JAVAC_COMPILE_TIMED_OUT, JAVAC_COMPILE_TERMINATED, JAVAC_COMPILE_NO_DIAGNOSTICS})
# B1-RUN4-MAVEN-TEST-ACQUISITION-INCOMPLETE-001: a Maven TEST run that still lacked a dependency/plugin after its one bounded acquisition (the validator's typed
# ``acquisition_incomplete`` fact) judged nothing about the candidate: the modules that could not resolve never executed (MEASURED, B1 run 4 s2: four reactor modules,
# 85 cases, missing after the acquisition timed out). The test gate carries this code so the existing environment stop owns it, never the regression comparator.
MAVEN_TEST_ACQUISITION_INCOMPLETE = "MAVEN_TEST_ACQUISITION_INCOMPLETE"
# The codes of a build tool that DID start or produced no interpretable verdict (the gate words them "returned no trustworthy verdict" instead of "could not start").
MAVEN_VALIDATE_NO_VERDICT_CODES = frozenset({MAVEN_VALIDATE_TIMED_OUT, MAVEN_VALIDATE_TERMINATED, MAVEN_VALIDATE_RESOLUTION_UNVERIFIED, MAVEN_VALIDATE_NO_DIAGNOSTICS,
                                             MAVEN_VALIDATE_OPERATOR_CONFIG_INVALID, MAVEN_VALIDATE_MODEL_TEXT_CONTAMINATED, MAVEN_COMPILE_INDETERMINATE,
                                             GRADLE_COMPILE_INDETERMINATE, JAVAC_COMPILE_INDETERMINATE, MAVEN_TEST_ACQUISITION_INCOMPLETE}) | COMPILE_NO_VERDICT_CODES


def compile_environment_result(code: str, output: str) -> Dict[str, Any]:
    """The compile gate's typed "no trustworthy verdict" result (F9): ``success`` False plus the ``environment_reason_code`` the gates already consume
    (``_stop_on_environment_gate_result`` raises it as ``verification_infrastructure_failure``). Never a PASS, never a candidate conviction."""
    return {"success": False, "environment_reason_code": code, "output": output}


def compile_no_verdict_result(validation_result: Dict[str, Any], command_result: Mapping[str, Any]) -> Dict[str, Any]:
    """Slice F: a compile gate result (built by ``_validation_result`` with the typed code) plus the diagnostics of the run that gave no verdict - its exit status, whether it
    timed out and the acquisition phase's bounded record (``acquisition_evidence``: useful evidence, truncated, NOT authority for ownership). Never a PASS, never a conviction."""
    result = dict(validation_result)
    result["returncode"] = command_result.get("returncode")
    if command_result.get("timeout"):
        result["timed_out"] = True
    if command_result.get("acquisition_evidence") is not None:
        result["acquisition_evidence"] = command_result["acquisition_evidence"]
    return result

# Resolution / transport diagnostics, as real Maven 3.9 prints them (recorded: tests/fixtures/maven_validate and the live logs they cite). Any of them makes the POM verdict untrustworthy,
# because a model problem reported next to an unresolved parent / BOM / plugin is usually a cascade of the failed resolution (the recorded env-T2 output shows exactly that).
_MAVEN_RESOLUTION_OR_TRANSPORT_RE = re.compile(
    r"Could not transfer|Could not find artifact|in offline mode|Non-resolvable (?:parent|import) POM|Unresolveable build extension|could not be resolved|"
    r"Could not resolve (?:dependencies|plugin|artifact)|Failed to read artifact descriptor|Failed to process POM for|Unable to get dependency information|"
    r"MAVEN_ACQUISITION_INCOMPLETE|(?:Connect|Read) timed out|Connection (?:refused|reset)|Unknown ?[Hh]ost|Temporary failure in name resolution|"
    r"PKIX path|SSLHandshake|Network is unreachable|No route to host|status code: \d{3}|Transfer failed|Failure to transfer|Checksum validation failed|nodename nor servname"
)
# Maven's diagnostics about its OWN operator-level documents (the user / global settings and the toolchains file), recorded in tests/fixtures/maven_validate/recorded_operator_config.json:
# `[ERROR] 1 problem was encountered while building the effective settings` / `[FATAL] Non-parseable settings <file>: Duplicated tag ... @ <file>, line 2, column 54`. They share the
# located-problem shape (`Duplicated tag`, `@ ..., line N, column M`) of a POM-model problem, but name a document the candidate did not write and the Developer cannot repair.
# Anchored to the start of a Maven log line: Maven also echoes candidate bytes (`position: ... seen ...<!-- ... -->`) and candidate paths into the same stream, so the same words inside a
# POM's own comment, URL or module directory name (all measured, recorded as pom_defect_*) must not reclassify a genuine POM defect. Maven reads `.mvn/maven.config`, so a candidate that
# points `-s` at a settings file it wrote is also seen here as an operator document: no repair is offered, and the run stops (fail closed) rather than convicting a document the POM check
# never judged.
_MAVEN_OPERATOR_CONFIG_RE = re.compile(
    r"^\[(?:ERROR|FATAL)\] (?:Non-(?:parseable|readable) (?:settings|toolchains)\b|\d+ problems? (?:was|were) encountered while building the effective (?:settings|toolchains))", re.MULTILINE)
# Maven's own POM-model diagnostics (a located model problem, a malformed / non-parseable document, an unknown packaging, ...).
_MAVEN_POM_MODEL_PROBLEM_RE = re.compile(
    r"Non-parseable POM|Malformed POM|Expected root element|Unrecognised tag|Duplicated tag|Unknown packaging|Invalid packaging|Invalid POM|"
    r"@ line \d+, column \d+|Child module .{1,300} does not exist"
)


def classify_maven_validate_failure(returncode: int, timed_out: bool, combined_output: str, *, model_text_contaminated: Optional[str] = None) -> Optional[str]:
    """Why a failed (non-zero) ``mvn validate`` may NOT convict the POM: the environment reason code, or None when Maven ran and rejected the POM with trustworthy model diagnostics.

    Order: a timeout and a signal kill carry no verdict; Maven's own refusal of an operator document (settings / toolchains) is not a POM verdict; resolution / transport evidence (checked BEFORE model problems - a cascade is not a verdict) makes any model message
    untrustworthy; only then do located POM-model diagnostics convict; a non-zero exit with neither is uninterpretable. Captured output is the caller's to preserve.

    ``model_text_contaminated`` (maven_model_text_assessment): when the candidate's own POM set holds a line break in a field Maven echoes, the combined text cannot be attributed, so every
    text-derived decision below is withheld and the result is the typed stop; a timeout and a signal kill keep their own, non-text codes. A recognised modelVersion abort is the typed
    no-diagnostics stop before any other text is read."""
    if timed_out:
        return MAVEN_VALIDATE_TIMED_OUT
    if returncode < 0:
        return MAVEN_VALIDATE_TERMINATED
    if model_text_contaminated is not None:
        return MAVEN_VALIDATE_MODEL_TEXT_CONTAMINATED
    if maven_model_read_abort(combined_output):
        return MAVEN_VALIDATE_NO_DIAGNOSTICS
    if _MAVEN_OPERATOR_CONFIG_RE.search(combined_output):
        return MAVEN_VALIDATE_OPERATOR_CONFIG_INVALID
    if (classify_maven_offline_failure_text(combined_output) is OfflineFailureKind.MISSING_DEPENDENCY
            or _MAVEN_RESOLUTION_OR_TRANSPORT_RE.search(maven_resolution_decision_view(combined_output))):
        return MAVEN_VALIDATE_RESOLUTION_UNVERIFIED
    if _MAVEN_POM_MODEL_PROBLEM_RE.search(combined_output):
        return None
    return MAVEN_VALIDATE_NO_DIAGNOSTICS
# --- Slice F: the compile-gate classifier ---------------------------------------------------------------------------------------------------------------------------------
# The compiler's verdict on the SOURCE is the only thing that may convict it. Maven prints one `[ERROR] <abs path>.java:[line,col] <message>` line per javac error; Gradle's javac
# output is `<abs path>.java:<line>: error: <message>`. Both are anchored to the start of a build-output line: Maven's own `[ERROR] ` prefix, and for Gradle (whose javac output
# carries no prefix and echoes the offending source line raw) an absolute path that is never `//`, so a source line javac echoes cannot pose as one. A `[WARNING] ...java:[l,c]`
# line is not a conviction and is not suppression either. A summary line (`COMPILATION ERROR`,
# `Compilation failure`) is printed by the build tool whether or not a located diagnostic exists, so it supports located evidence but never substitutes for it.
_MAVEN_LOCATED_SOURCE_ERROR_RE = re.compile(r"^\[ERROR\] (?!\s)[^\n]*?\.java:\[\d+,\d+\] \S", re.MULTILINE)
_GRADLE_LOCATED_SOURCE_ERROR_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|/(?!/))[^\n]*?\.java:\d+: error: \S", re.MULTILINE)
# Error-level dependency / plugin resolution, acquisition and transfer failures (Maven resolves them before it compiles, so they never coexist with a located source error).
# The existing resolution/transport pattern plus the wordings the measured Maven 3.9 adds: a cached failure ("was not found in <repo> during a previous attempt"), the
# dependency-collection variant and an unavailable ("present, but unavailable") artifact. Applied to `[ERROR]` lines only: a `[WARNING] Could not transfer metadata` is noise.
_MAVEN_COMPILE_RESOLUTION_RE = re.compile(
    _MAVEN_RESOLUTION_OR_TRANSPORT_RE.pattern
    + r"|Could not resolve|Could not collect dependencies|was not found in .{1,400} during a previous attempt|\(present, but unavailable\)|Cannot access .{1,400} in offline mode"
)
_MAVEN_ACQUISITION_MARKER_RE = re.compile(r"^MAVEN_ACQUISITION_INCOMPLETE:", re.MULTILINE)
# Gradle has no log levels: anchored to the start of its failure-report lines (`> Could not resolve ...`, `Could not GET ...`, ...).
_GRADLE_COMPILE_RESOLUTION_RE = re.compile(
    r"^[ >*]*(?:Could not (?:resolve|GET|HEAD|POST|PUT|download|determine the dependencies)|No cached version of|Cannot resolve external dependency|"
    r"Plugin \[id: [^\n]*was not found|Failed to (?:resolve|transfer)|(?:java\.net\.)?(?:UnknownHostException|ConnectException|SocketTimeoutException)|"
    r"(?:javax\.net\.ssl\.)?SSLHandshakeException|PKIX path|(?:Connect|Read) timed out|Connection (?:refused|reset)|Network is unreachable|No route to host)"
    r"|^GRADLE_ACQUISITION_INCOMPLETE:|^GRADLE_DISTRIBUTION_UNAVAILABLE", re.MULTILINE)


def _has_resolution_failure(build_system: str, output: str) -> bool:
    if build_system == "gradle":
        return bool(_GRADLE_COMPILE_RESOLUTION_RE.search(output))
    view = maven_resolution_decision_view(output)
    if _MAVEN_ACQUISITION_MARKER_RE.search(view):
        return True
    return any(_MAVEN_COMPILE_RESOLUTION_RE.search(line) for line in view.splitlines()
               if line.startswith("[ERROR]") and not _MAVEN_LOCATED_SOURCE_ERROR_RE.match(line))


# MAVEN-GATE-FORMATTER-APPLY-MODE-001 (owner ruling 2026-12-04 s8, item 2: "narrow correction ... preserve non-mutating verification", global CI=true REJECTED).
# MEASURED (B2 live-4 records + s8 host characterization on maven-resolver ef1d769, ~/kriya-brownfield/b2-desktop/evidence/maven-gate-s8/): Apache maven-parent
# binds Spotless to process-sources with ``<goal>${spotless.action}</goal>`` and sets that property from two env-activated profiles (env.CI -> check, !env.CI ->
# apply). The B1 CLI scripts exported CI=true (passed into the container by sandbox_env_allowlist), so B1's gates ran ``check`` and an unformatted candidate reached
# the formatter correction; the desktop launch has no CI, so the same gate ran ``apply``, rewrote the candidate inside the gate tree and stopped the run
# (VERIFICATION_GATE_MUTATED_TRACKED_FILES). A command-line user property outranks a profile property in Maven's model interpolation, so every Maven command a
# validator runs carries ``-Dspotless.action=check``: the gate verifies formatting exactly as B1 did, with or without CI (MEASURED: identical [ERROR] blocks), and
# the formatter correction's explicit ``spotless:apply`` goal is unaffected (MEASURED: it still formats its copy). Nothing else changes: no environment variable,
# no profile selection, and in a build that never reads ``spotless.action`` the property is inert. A project that binds a mutating goal by any other means still
# meets the gate-tree check (fail closed).
MAVEN_GATE_VERIFICATION_PROPERTIES: Tuple[str, ...] = ("-Dspotless.action=check",)


def maven_verification_argv(argv: Sequence[str]) -> List[str]:
    """``argv`` with the gate's verification-mode properties right after ``mvn`` (idempotent; any other command unchanged). A property the command itself
    declares later still wins, as Maven reads the last one - a mutating value then meets the gate-tree check, never a silent rewrite."""
    if not argv or argv[0] != "mvn":
        return list(argv)
    return [argv[0], *[prop for prop in MAVEN_GATE_VERIFICATION_PROPERTIES if prop not in argv[1:]], *argv[1:]]


# MAVEN-SPOTLESS-CHECK-ATTRIBUTION-001 (owner GO 2026-11-20). MEASURED in Brownfield B1 run 2 (run 20261120T211853-8ccffd1d, recorded verbatim in
# tests/fixtures/maven_compile/b1_run2_spotless_check.json): `mvn clean compile` ran Spotless 3.10.2 `check`, which rejected the one file the candidate had written, and the
# build failed with NO `File.java:[l,c]` line, so the rejection was reported as MAVEN_COMPILE_NO_DIAGNOSTICS (infrastructure, terminal) and the Developer never saw it.
# The one closed case below recognizes exactly the measured block and nothing near it:
#   [ERROR] Failed to execute goal com.diffplug.spotless:spotless-maven-plugin:<version>:check (<execution>) on project <artifactId>: The following files had format violations:
#   [ERROR]     <path relative to that module>                 (one or more; "[ERROR]" + 5 spaces)
#   [ERROR]         <diff line>                                ("[ERROR]" + 9 spaces; the candidate's own text, never read as a path or a terminator)
#   [ERROR]     ... (N more lines that didn't fit)
#   [ERROR] Run 'mvn spotless:apply' to fix these violations.
# The text alone is NEVER the authority (it can be printed by anything the build runs): the block only NAMES files, and conviction additionally needs filesystem facts the
# output cannot forge - see maven_formatter_rejection_is_candidate_owned. `apply` mode, any other plugin, a second failed goal, an unknown line inside the block or a block
# with no terminator are not this case and stay a no-verdict.
_MAVEN_FAILED_GOAL_PREFIX = "[ERROR] Failed to execute goal "
_SPOTLESS_CHECK_FAILED_GOAL_RE = re.compile(
    r"\[ERROR\] Failed to execute goal com\.diffplug\.spotless:spotless-maven-plugin:[0-9][0-9A-Za-z.\-]{0,40}:check \([A-Za-z0-9_.\-]{1,80}\) on project "
    r"([A-Za-z0-9_.\-]{1,200}): The following files had format violations:")
_SPOTLESS_PATH_PREFIX = "[ERROR]     "
_SPOTLESS_DIFF_PREFIX = "[ERROR]         "
_SPOTLESS_TRUNCATED_RE = re.compile(r"\[ERROR\]     \.\.\. \(\d{1,9} more lines that didn't fit\)")
_SPOTLESS_BLOCK_END = "[ERROR] Run 'mvn spotless:apply' to fix these violations."
_MAX_FORMATTER_PATHS = 64


@dataclass(frozen=True)
class MavenFormatterRejection:
    """What a Spotless ``check`` failure block NAMES: the reactor project (its artifactId, as Maven prints it) and the module-relative paths. A claim, not a fact."""
    project: str
    paths: Tuple[str, ...]


@dataclass(frozen=True)
class MavenCandidateContext:
    """The trusted facts a compile gate already holds about its candidate (transported by the Maven adapter, never derived from output): the tree Maven built, the
    authoritative tree the candidate was derived from (None or the same tree: there is no candidate to own anything), the gate's own workspace-relative file list and
    ``candidate_write_paths`` - the PROVENANCE: the current work unit's authorized-writer set (``GenerationState.all_files_written``: added only by the staged commit
    batch for bytes that differ from the captured original, discarded for a deletion or an identical rewrite, new for every work unit), as the candidate gate handed
    it to its validator. None: no provenance reached this gate, so nothing is attributed to a candidate."""
    workspace_root: str
    baseline_root: Optional[str]
    gate_files: Tuple[str, ...]
    candidate_write_paths: Optional[Tuple[str, ...]] = None


def _plain_relative_path(path: str) -> bool:
    if not path or path != path.strip() or path.startswith("/") or "\\" in path or any(ord(char) < 32 or ord(char) == 127 for char in path):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def maven_spotless_check_rejection(combined_output: str) -> Optional[MavenFormatterRejection]:
    """The files one Spotless ``check`` failure names, or None for anything but exactly the measured block (see the comment above). Lines are split on ``\\n`` ONLY: a
    diff line is the candidate's text and may hold any other line-break character, which must not start a new line here."""
    lines = combined_output.split("\n")
    failed_goals = [index for index, line in enumerate(lines) if line.startswith(_MAVEN_FAILED_GOAL_PREFIX)]
    if len(failed_goals) != 1:
        return None
    opening = _SPOTLESS_CHECK_FAILED_GOAL_RE.fullmatch(lines[failed_goals[0]])
    if opening is None:
        return None
    paths: List[str] = []
    for line in lines[failed_goals[0] + 1:]:
        if line == _SPOTLESS_BLOCK_END:
            return MavenFormatterRejection(opening.group(1), tuple(paths)) if paths else None
        if line.startswith(_SPOTLESS_DIFF_PREFIX) or _SPOTLESS_TRUNCATED_RE.fullmatch(line):
            if not paths:
                return None
            continue
        if not line.startswith(_SPOTLESS_PATH_PREFIX):
            return None
        path = line[len(_SPOTLESS_PATH_PREFIX):]
        if not _plain_relative_path(path) or path in paths or len(paths) >= _MAX_FORMATTER_PATHS:
            return None
        paths.append(path)
    return None


def _maven_reactor_module_dirs(root: str) -> Optional[Dict[str, List[str]]]:
    """artifactId -> the real directories of the reactor modules declaring it, walked from the root ``pom.xml`` through ``<modules>`` only (never a directory scan: a test
    resource POM is not a reactor module). None whenever the map cannot be derived completely (unreadable or malformed POM, a module that is missing or outside the
    workspace, no single artifactId, too many POMs): the caller fails closed."""
    found: Dict[str, List[str]] = {}
    seen: set = set()
    queue = [os.path.join(root, "pom.xml")]
    while queue:
        real = os.path.realpath(queue.pop())
        if real in seen:
            continue
        seen.add(real)
        if len(seen) > _MAX_MODEL_POMS or not os.path.isfile(real):
            return None
        try:
            project = ET.parse(real).getroot()
        except (ET.ParseError, OSError, ValueError):
            return None
        artifact_ids = [value.strip() for value in _field_values(project, MAVEN_NEWLINE_ECHO_FIELDS["artifactId"])]
        if len(artifact_ids) != 1 or not artifact_ids[0]:
            return None
        found.setdefault(artifact_ids[0], []).append(os.path.dirname(real))
        for module in _field_values(project, MAVEN_NEWLINE_ECHO_FIELDS["module"]):
            target = os.path.realpath(os.path.join(os.path.dirname(real), module.strip()))
            if not os.path.exists(target) or path_relation(root, target) is not PathRelation.WITHIN:
                return None
            queue.append(os.path.join(target, "pom.xml") if os.path.isdir(target) else target)
    return found


def _is_unaliased_regular_file(path: str) -> bool:
    return os.path.realpath(path) == path and os.path.isfile(path)


def maven_formatter_rejection_is_candidate_owned(rejection: MavenFormatterRejection, context: MavenCandidateContext) -> bool:
    """True only when EVERY file the rejection names is provably the candidate's own, from filesystem facts the build output cannot forge:

    * PROVENANCE: the gate transported the current work unit's authorized-writer set, and every named path is in it. This alone decides whose the file is; a file
      that merely differs from the baseline (an external edit, an earlier unit's change, Kriya's own pom correction) is not the candidate's;
    * a candidate exists at all: the built tree and the authoritative baseline tree are two different trees (a baseline / replay validator has none);
    * the named project is exactly ONE module of the reactor declared from the root POM (an unknown or twice-declared artifactId is ambiguous);
    * each path, resolved under that module, stays inside the tree, is in the gate's own file list, and is a regular file reached through no symlink;
    * cross-check, never provenance: its bytes differ from the baseline tree's file at the same path, or the baseline has no such file (a written path whose bytes
      equal the baseline contradicts the write set, so nothing is attributed).

    Anything else - including any filesystem error - is False: the rejection is not attributed and the caller keeps its no-verdict."""
    return _module_paths_are_candidate_owned(rejection.project, rejection.paths, context)


def _module_paths_are_candidate_owned(project: str, module_paths: Sequence[str], context: MavenCandidateContext) -> bool:
    """The provenance rule above, for ``module_paths`` relative to the reactor module declaring ``project``; shared by the Spotless and the checkstyle-parse
    convictions so the two can never drift apart."""
    try:
        if not context.baseline_root or context.candidate_write_paths is None:
            return False
        written = {os.path.normpath(path) for path in context.candidate_write_paths if not os.path.isabs(path)}
        root, baseline = os.path.realpath(context.workspace_root), os.path.realpath(context.baseline_root)
        if root == baseline:
            return False
        modules = _maven_reactor_module_dirs(root)
        declaring = (modules or {}).get(project, [])
        if len(declaring) != 1 or not module_paths:
            return False
        module_rel = os.path.relpath(declaring[0], root)
        gate_files = {os.path.normpath(path) for path in context.gate_files if not os.path.isabs(path)}
        for path in module_paths:
            if not _plain_relative_path(path):
                return False
            rel = os.path.normpath(os.path.join(module_rel, *path.split("/")))
            if os.path.isabs(rel) or rel.split(os.sep, 1)[0] == os.pardir or rel not in written or rel not in gate_files:
                return False
            built, original = os.path.join(root, rel), os.path.join(baseline, rel)
            if not _is_unaliased_regular_file(built):
                return False
            if os.path.lexists(original) and (not _is_unaliased_regular_file(original) or _sha256_of(built) == _sha256_of(original)):
                return False
        return True
    except (OSError, ValueError):
        return False


# MAVEN-CHECKSTYLE-PARSE-NO-DIAGNOSTICS-001 (owner ruling 2026-12-04 s8, item 3). MEASURED (B2: maven-resolver ef1d769, maven-checkstyle-plugin 3.6.0 from
# maven-parent 50, offline, JDK 21, in Kriya's own gate view; ~/kriya-brownfield/b2-desktop/evidence/maven-gate-s8/): maven-parent binds checkstyle-check to
# process-sources BEFORE Spotless and javac, so a candidate Java SYNTAX error never reaches javac. Checkstyle's own parser fails the build with exactly one
# failed-goal line and no ``File.java:[l,c]`` line (a checkstyle RULE violation prints a located ``[l,c]`` line and is convicted by the located check):
#   [ERROR] Failed to execute goal org.apache.maven.plugins:maven-checkstyle-plugin:<version>:check (<execution>) on project <artifactId>: Failed during checkstyle
#   configuration: Exception was thrown while processing <abs>: IllegalStateException occurred while parsing file <abs>. <line>:<col>: <parser message> -> [Help 1]
# <abs> is the file's absolute path in the tree Maven built: the gate tree itself, or the container's workspace mount for a contained gate. Same rule as Spotless: the
# text only NAMES the file; conviction needs the same provenance facts (_module_paths_are_candidate_owned), so a parse failure of a file the candidate did not write
# (project-owned, an earlier unit's) stays MAVEN_COMPILE_NO_DIAGNOSTICS. Any other wording, a second failed goal, two different paths or a path outside the built
# tree is not this case and stays a no-verdict.
_CHECKSTYLE_PARSE_FAILED_GOAL_RE = re.compile(
    r"\[ERROR\] Failed to execute goal org\.apache\.maven\.plugins:maven-checkstyle-plugin:[0-9][0-9A-Za-z.\-]{0,40}:check \([A-Za-z0-9_.\-]{1,80}\) on project "
    r"([A-Za-z0-9_.\-]{1,200}): Failed during checkstyle configuration: Exception was thrown while processing (/[^\n]{1,4096}?\.java): "
    r"IllegalStateException occurred while parsing file \2\. (\d{1,9}):(\d{1,9}): [^\n]{1,4000}? -> \[Help 1\]")


@dataclass(frozen=True)
class MavenCheckstyleParseFailure:
    """What one checkstyle parse failure NAMES: the reactor project, the absolute path as printed, and the parser's line and column. A claim, not a fact."""
    project: str
    path: str
    line: int
    column: int


def maven_checkstyle_parse_failure(combined_output: str) -> Optional[MavenCheckstyleParseFailure]:
    """The file one checkstyle parse failure names, or None for anything but exactly the measured line (see the comment above). Split on ``\\n`` only."""
    failed_goals = [line for line in combined_output.split("\n") if line.startswith(_MAVEN_FAILED_GOAL_PREFIX)]
    if len(failed_goals) != 1:
        return None
    match = _CHECKSTYLE_PARSE_FAILED_GOAL_RE.fullmatch(failed_goals[0])
    if match is None:
        return None
    return MavenCheckstyleParseFailure(match.group(1), match.group(2), int(match.group(3)), int(match.group(4)))


def _built_tree_relative_path(absolute: str, workspace_root: str) -> Optional[str]:
    """``absolute`` (as a tool printed it) relative to the tree Maven built: under the gate tree's own path (either spelling) or the container's workspace mount.
    None for any other location; never a filesystem lookup through the printed path."""
    for prefix in dict.fromkeys((workspace_root, os.path.realpath(workspace_root), CONTAINER_WORKSPACE_MOUNT)):
        prefix = prefix.rstrip("/")
        if prefix and absolute.startswith(prefix + "/"):
            rel = absolute[len(prefix) + 1:]
            return rel if _plain_relative_path(rel) else None
    return None


def _owned_checkstyle_parse_failure(returncode: int, combined_output: str,
                                    candidate_context: Optional[MavenCandidateContext]) -> Optional[MavenCheckstyleParseFailure]:
    """The checkstyle-parse conviction (MAVEN-CHECKSTYLE-PARSE-NO-DIAGNOSTICS-001): the failure a positive exit's output names, when the named file is provably the
    current work unit's own; None otherwise."""
    if returncode <= 0 or candidate_context is None:
        return None
    failure = maven_checkstyle_parse_failure(combined_output)
    if failure is None:
        return None
    rel = _built_tree_relative_path(failure.path, candidate_context.workspace_root)
    if rel is None:
        return None
    try:
        modules = _maven_reactor_module_dirs(os.path.realpath(candidate_context.workspace_root))
        declaring = (modules or {}).get(failure.project, [])
        if len(declaring) != 1:
            return None
        module_rel = os.path.relpath(declaring[0], os.path.realpath(candidate_context.workspace_root))
        module_path = rel if module_rel == os.curdir else os.path.relpath(rel, module_rel)
    except (OSError, ValueError):
        return None
    # a path outside the named project's module comes back with a ``..`` part, which _module_paths_are_candidate_owned refuses (_plain_relative_path)
    return failure if _module_paths_are_candidate_owned(failure.project, (module_path.replace(os.sep, "/"),), candidate_context) else None


def classify_compile_failure(build_system: str, returncode: int, timed_out: bool, combined_output: str, *, model_text_untrustworthy: Optional[str] = None,
                             candidate_context: Optional[MavenCandidateContext] = None) -> Optional[str]:
    """Why a failed (non-zero) ``mvn``/``gradle`` compile may NOT convict the candidate's source: the environment reason code, or None when positively located compiler
    evidence shows the source was judged (a source failure).

    ``candidate_context`` (Maven only; MAVEN-SPOTLESS-CHECK-ATTRIBUTION-001): with it, a positive ordinary exit whose output is exactly one Spotless ``check`` rejection
    naming ONLY files of the current work unit's authorized-writer set is a candidate failure too (None), checked last, after every no-verdict above it. Without it (the default, and every
    Gradle call) the same output stays MAVEN_COMPILE_NO_DIAGNOSTICS.

    Order: a timeout and a host signal kill (no exit status) carry no verdict; Maven's refusal of its own operator documents is not a source verdict; error-level
    resolution / acquisition / transfer failures are NO verdict (whether a bad coordinate or an absent cache entry caused them is not inferred from text); only then does a
    located source diagnostic convict - whatever the exit status, so a build tool killed after javac reported (a contained 128+signal exit) still convicts what javac judged
    - and a non-zero exit with no located diagnostic is NO verdict (a contained signal-style exit is named as terminated). Captured output is the caller's to preserve.

    ``model_text_untrustworthy`` (``MavenModelTextAssessment.text_untrustworthy``, Maven only): the candidate's POM set holds a line break in a field Maven echoes, or is not well-formed XML, so
    a located diagnostic in the output may be the candidate's own forged line (MEASURED: a newline in ``packaging`` convicted the source). No source authority is drawn from that text: the typed
    stop. A timeout and a signal kill keep their own non-text codes."""
    gradle = build_system == "gradle"
    if timed_out:
        return GRADLE_COMPILE_TIMED_OUT if gradle else MAVEN_COMPILE_TIMED_OUT
    if returncode < 0:
        return GRADLE_COMPILE_TERMINATED if gradle else MAVEN_COMPILE_TERMINATED
    if not gradle and model_text_untrustworthy is not None:
        return MAVEN_COMPILE_MODEL_TEXT_CONTAMINATED
    if not gradle and maven_model_read_abort(combined_output):
        return MAVEN_COMPILE_NO_DIAGNOSTICS   # a modelVersion abort (owner decision A): Maven never reached the sources, and text after the opening is the candidate's, so no resolution / located-source scan
    if not gradle and _MAVEN_OPERATOR_CONFIG_RE.search(combined_output):
        return MAVEN_COMPILE_OPERATOR_CONFIG_INVALID
    if _has_resolution_failure(build_system, combined_output):
        return GRADLE_COMPILE_RESOLUTION_UNVERIFIED if gradle else MAVEN_COMPILE_RESOLUTION_UNVERIFIED
    located = _GRADLE_LOCATED_SOURCE_ERROR_RE if gradle else _MAVEN_LOCATED_SOURCE_ERROR_RE
    if located.search(combined_output):
        return None
    if returncode in _POSIX_SIGNAL_EXIT_CODE_RANGE:
        return GRADLE_COMPILE_TERMINATED if gradle else MAVEN_COMPILE_TERMINATED
    if not gradle and _owned_spotless_rejection(returncode, combined_output, candidate_context) is not None:
        return None
    if not gradle and _owned_checkstyle_parse_failure(returncode, combined_output, candidate_context) is not None:
        return None   # MAVEN-CHECKSTYLE-PARSE-NO-DIAGNOSTICS-001: the candidate's own file does not parse; the Developer reads checkstyle's located parser message
    return GRADLE_COMPILE_NO_DIAGNOSTICS if gradle else MAVEN_COMPILE_NO_DIAGNOSTICS


def _owned_spotless_rejection(returncode: int, combined_output: str, candidate_context: Optional[MavenCandidateContext]) -> Optional[MavenFormatterRejection]:
    """The one Spotless conviction (MAVEN-SPOTLESS-CHECK-ATTRIBUTION-001): the rejection a positive exit's output names, when every named file is provably the current
    work unit's own; None otherwise. ``classify_compile_failure`` convicts with it and ``maven_candidate_formatter_rejection`` triggers the formatter with it."""
    if returncode <= 0 or candidate_context is None:
        return None
    rejection = maven_spotless_check_rejection(combined_output)
    if rejection is not None and maven_formatter_rejection_is_candidate_owned(rejection, candidate_context):
        return rejection
    return None


def maven_candidate_formatter_rejection(returncode: int, timed_out: bool, combined_output: str, *, model_text_untrustworthy: Optional[str],
                                        candidate_context: Optional[MavenCandidateContext]) -> Optional[MavenFormatterRejection]:
    """MAVEN-SPOTLESS-FORMATTER-CORRECTION-001: the owned Spotless rejection that IS this failed compile's verdict, or None. The same decision
    ``classify_compile_failure`` takes, in its order, never a second parse: every no-verdict comes first, a located compiler diagnostic convicts the source (a source
    failure is the Developer's, never the formatter's), and only then the owned rejection - the formatter's only trigger."""
    if classify_compile_failure("maven", returncode, timed_out, combined_output, model_text_untrustworthy=model_text_untrustworthy,
                                candidate_context=candidate_context) is not None:
        return None
    if _MAVEN_LOCATED_SOURCE_ERROR_RE.search(combined_output):
        return None
    return _owned_spotless_rejection(returncode, combined_output, candidate_context)


# MAVEN-SPOTLESS-FORMATTER-CORRECTION-001 (owner GO 2026-11-24). MEASURED (b1/spotless_char, 2026-11-24): the frozen experiment-3 candidate fails the project's own
# `spotless:check` (base ef1d769 passes it); the project's own `spotless:apply` on a disposable copy changed exactly 4 candidate-written files (+25/-25) and nothing
# else, and the applied tree passes the check. The correction runs inside the compile gate that convicted (its R3 dependency layer, offline, network denied), on a
# Kriya-owned copy of the bound tree; only the formatted bytes of candidate-written files come back, and the gate orchestrator stages them through the authorized
# writer. Every outcome is one closed code; anything but APPLIED leaves the original rejection as the ordinary repairable compile failure it already is.
MAVEN_FORMATTER_APPLIED = "MAVEN_FORMATTER_APPLIED"                          # only candidate-written files changed: their formatted bytes are returned
MAVEN_FORMATTER_NO_CHANGE = "MAVEN_FORMATTER_NO_CHANGE"                      # the formatter ran and changed nothing
MAVEN_FORMATTER_UNBOUND = "MAVEN_FORMATTER_UNBOUND"                          # no bound gate view: no proven tree to copy
MAVEN_FORMATTER_COPY_UNPROVEN = "MAVEN_FORMATTER_COPY_UNPROVEN"              # the copy does not hold the bound content
MAVEN_FORMATTER_OFFLINE_UNAVAILABLE = "MAVEN_FORMATTER_OFFLINE_UNAVAILABLE"  # the offline run misses an artifact: never acquired here
MAVEN_FORMATTER_RUN_FAILED = "MAVEN_FORMATTER_RUN_FAILED"                    # any other failed, timed-out, killed or never-started run
MAVEN_FORMATTER_UNAUTHORIZED_CHANGE = "MAVEN_FORMATTER_UNAUTHORIZED_CHANGE"  # a creation, deletion, mode or link change, or a change outside the authorized files
MAVEN_FORMATTER_STAGING_REFUSED = "MAVEN_FORMATTER_STAGING_REFUSED"          # applied in the copy, but the candidate no longer matched it (staging or carrying refused)
MAVEN_FORMATTER_REASON_CODES = frozenset({
    MAVEN_FORMATTER_APPLIED, MAVEN_FORMATTER_NO_CHANGE, MAVEN_FORMATTER_UNBOUND, MAVEN_FORMATTER_COPY_UNPROVEN,
    MAVEN_FORMATTER_OFFLINE_UNAVAILABLE, MAVEN_FORMATTER_RUN_FAILED, MAVEN_FORMATTER_UNAUTHORIZED_CHANGE, MAVEN_FORMATTER_STAGING_REFUSED,
})


@dataclass(frozen=True)
class MavenFormatterCorrection:
    """One formatter run's outcome. ``formatted`` (workspace-relative path, formatted bytes) is non-empty only for APPLIED; ``violations`` names what refused it."""
    reason_code: str
    formatted: Tuple[Tuple[str, bytes], ...] = ()
    violations: Tuple[str, ...] = ()
    returncode: Optional[int] = None
    detail: str = ""


def tree_file_identities(root: str) -> Dict[str, Optional[str]]:
    """Every file and link under ``root`` with its content identity (``kriya.repository.snapshot``: permission bits + raw digest, or the link target), the root's
    own ``.git`` / ``.kriya`` (containment's mount targets in a Kriya-owned tree, never candidate content) excluded. A linked directory is a link, never walked."""
    from kriya.repository.snapshot import _content_identity

    found: Dict[str, Optional[str]] = {}
    for directory, dirnames, filenames in os.walk(root):
        relative = os.path.relpath(directory, root)
        dirnames[:] = [name for name in dirnames if not (relative == "." and name in (".git", KRIYA_DIRECTORY_NAME))]
        for name in list(dirnames) + filenames:
            path = os.path.join(directory, name)
            if name in filenames or os.path.islink(path):
                found[os.path.normpath(os.path.join(relative, name))] = _content_identity(path)
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(directory, name))]
    return found


def maven_module_build_dirs(root: str) -> Tuple[str, ...]:
    """The ``target`` directory of every reactor module declared from ``root``'s POM (relative to ``root``): where a Maven plugin's own output may appear. Empty when
    the reactor cannot be derived completely, so nothing may be created at all (fail closed)."""
    modules = _maven_reactor_module_dirs(root)
    if modules is None:
        return ()
    real_root = os.path.realpath(root)
    dirs = sorted({os.path.normpath(os.path.join(os.path.relpath(path, real_root), "target")) for paths in modules.values() for path in paths})
    return tuple(path for path in dirs if path.split(os.sep, 1)[0] != os.pardir)   # relative paths: no component leaves the root


def formatter_tree_changes(before: Mapping[str, Optional[str]], after: Mapping[str, Optional[str]], authorized: Sequence[str],
                           creation_roots: Sequence[str]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """(changed, violations) between two ``tree_file_identities`` of the formatter's copy. Changed: an authorized regular file whose bytes changed and whose
    permission bits did not. A violation is everything else that differs: a deletion, a change to any other path, a mode change, a link, and a creation anywhere
    but under ``creation_roots`` (the reactor's build directories, where the formatter keeps its own index). ``spotlessFiles`` or the plugin's own scoping is never
    the boundary: this comparison of the whole copy is."""
    allowed = {os.path.normpath(path) for path in authorized}
    changed: List[str] = []
    violations: List[str] = []
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if old is None:
            in_build_dir = any(path.split(os.sep)[:len(root.split(os.sep))] == root.split(os.sep) and path != root for root in creation_roots)
            if not (in_build_dir and isinstance(new, str) and not new.startswith("link:") and new != "dir"):
                violations.append(f"created {path}")
            continue
        if new is None:
            violations.append(f"deleted {path}")
        elif path not in allowed:
            violations.append(f"changed {path}")
        elif old.startswith("link:") or new.startswith("link:") or old.split(":", 1)[0] != new.split(":", 1)[0]:
            violations.append(f"mode or kind changed {path}")
        else:
            changed.append(path)
    return tuple(changed), tuple(violations)


def classify_javac_failure(returncode: int, timed_out: bool, stderr: str, source_paths: Sequence[str]) -> Optional[str]:
    """Why a failed (non-zero) raw ``javac`` compile may NOT convict the candidate's source: the environment reason code, or None when javac positively judged the source.

    Only a diagnostic LOCATED AT ONE OF THE EXACT SOURCE PATHS this invocation was given convicts: a ``stderr`` line that begins with ``<path>:<line>: error:``. javac prints each
    path as it was passed, and echoes an offending source line verbatim, so the anchor is the line start plus exact membership in ``source_paths`` (measured: a forged
    ``Other.java:99: error:`` echoed from a text block, a forged ``N error`` trailer and a file named like a diagnostic never pose as a judgement of a passed path; the
    ``error: file not found: <name>`` form starts with ``error:``). Neither the exit status (a JVM that did not start also exits 1) nor the ``N error(s)`` trailer (forgeable, and absent
    from a killed run) is evidence.

    Order: a located diagnostic convicts first - what javac judged is not erased by a later timeout or signal; then a timeout; then a signal kill (host: no exit status; contained: 128+signal);
    then any other non-zero exit is NO verdict. The caller has already ruled out a never-started javac and an uninterpretable result."""
    if source_paths and re.search(r"^(?:" + "|".join(re.escape(path) for path in source_paths) + r"):\d+: error:", stderr, re.MULTILINE):
        return None
    if timed_out:
        return JAVAC_COMPILE_TIMED_OUT
    if returncode < 0 or returncode in _POSIX_SIGNAL_EXIT_CODE_RANGE:
        return JAVAC_COMPILE_TERMINATED
    return JAVAC_COMPILE_NO_DIAGNOSTICS


# The offline run still misses a dependency/plugin after one bounded,
# registry-scoped acquisition (the Maven marker's Gradle twin; a marker in
# the output, repair-eligible like Maven's: a candidate may have declared
# a coordinate that does not exist).
GRADLE_ACQUISITION_INCOMPLETE_MARKER = "GRADLE_ACQUISITION_INCOMPLETE:"

# The wrapper's own stage, before any Gradle code runs: it tries to obtain
# its distribution (MEASURED, cohort T3: "Downloading https://services.
# gradle.org/distributions/gradle-8.10.1-bin.zip" then
# "java.net.UnknownHostException: services.gradle.org" at
# org.gradle.wrapper.Install.forceFetch).
# Anchored on the wrapper's install/download stage only: the launcher frames
# (GradleWrapperMain, WrapperExecutor, BootstrapMainStarter) appear in any
# build error trace printed with --stacktrace and prove nothing (review).
_GRADLE_WRAPPER_START_RE = re.compile(
    r"org\.gradle\.wrapper\.(?:Install|Download)\b|Downloading https?://\S+/distributions/"
    r"|Could not (?:install|download) Gradle distribution|Distribution .* could not be (?:downloaded|installed)",
)
_GRADLE_OFFLINE_MISSING_RE = re.compile(
    r"Could not resolve all (?:files|dependencies|artifacts) for|No cached version of .* available for offline mode"
    r"|Plugin \[id: .*\] was not found|Could not download .* (?:from|in) offline mode|available for offline mode",
    re.IGNORECASE,
)


def gradle_wrapper_start_failed(combined_output: str) -> bool:
    """The wrapper never started Gradle: its distribution could not be
    obtained (the text is the wrapper's own, before any build script runs)."""
    return bool(_GRADLE_WRAPPER_START_RE.search(combined_output or ""))


def classify_gradle_offline_failure_text(combined_output: str) -> OfflineFailureKind:
    """MISSING_DEPENDENCY when Gradle's offline run named something it has
    not cached (a dependency, a plugin, or the wrapper's distribution);
    ORDINARY_FAILURE for anything else (a compile error, a failing test)."""
    text = combined_output or ""
    if gradle_wrapper_start_failed(text) or _GRADLE_OFFLINE_MISSING_RE.search(text):
        return OfflineFailureKind.MISSING_DEPENDENCY
    return OfflineFailureKind.ORDINARY_FAILURE


@dataclass(frozen=True)
class GradleWrapperDistribution:
    """What ``gradle/wrapper/gradle-wrapper.properties`` declares."""

    url: str
    name: str            # e.g. gradle-8.10.1-bin
    version: str         # e.g. 8.10.1
    url_hash: str        # Gradle's own distribution directory name for ``url``
    sha256: Optional[str]  # distributionSha256Sum, when declared


_WRAPPER_PROPERTIES = os.path.join("gradle", "wrapper", "gradle-wrapper.properties")
_DIST_NAME_RE = re.compile(r"^gradle-(\d+(?:\.\d+)*(?:-[a-z0-9]+)?)-(?:bin|all)$")


def gradle_distribution_hash(url: str) -> str:
    """Gradle's own name for a distribution's directory under
    ``wrapper/dists/<name>/``: the MD5 of the distribution URL as an unsigned
    base-36 integer (org.gradle.wrapper.PathAssembler.getHash; MEASURED
    against the host cache: gradle-8.10.1-bin.zip -> e90i968nv55tch01zkse4avv3)."""
    value = int.from_bytes(hashlib.md5(url.encode("utf-8")).digest(), "big")  # noqa: S324 - Gradle's own scheme, not security
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while value:
        value, rem = divmod(value, 36)
        out = digits[rem] + out
    return out or "0"


def parse_gradle_wrapper_properties(workspace_path: str) -> Optional[GradleWrapperDistribution]:
    """The wrapper distribution the project itself declares, or None when
    the project ships no wrapper properties, declares no distribution URL,
    or stores it anywhere but the default ``GRADLE_USER_HOME/wrapper/dists``
    (then Kriya does not know where the wrapper will look)."""
    path = os.path.join(workspace_path, _WRAPPER_PROPERTIES)
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    values: Dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith(("#", "!")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().replace("\\:", ":").replace("\\=", "=")
    url = values.get("distributionUrl", "")
    if not url:
        return None
    for key, default in (("distributionBase", "GRADLE_USER_HOME"), ("distributionPath", "wrapper/dists"),
                         ("zipStoreBase", "GRADLE_USER_HOME"), ("zipStorePath", "wrapper/dists")):
        if values.get(key, default) != default:
            return None
    name = url.rsplit("/", 1)[-1]
    if not name.endswith(".zip"):
        return None
    name = name[:-4]
    match = _DIST_NAME_RE.match(name)
    if match is None:
        return None
    sha256 = values.get("distributionSha256Sum") or None
    return GradleWrapperDistribution(url=url, name=name, version=match.group(1), url_hash=gradle_distribution_hash(url),
                                     sha256=sha256.lower() if sha256 else None)


def _sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def seed_gradle_distribution_from_host(
    workspace_path: str, cache_dir: str, *, host_gradle_home: Optional[str] = None,
) -> Dict[str, Any]:
    """GRADLE-WRAPPER-CONTAINMENT-001, owner-decided order step 2: before any
    network, copy the project's declared wrapper distribution from the host
    user's own Gradle cache into the Kriya-managed Gradle home when - and
    only when - its identity is verified: the host directory is Gradle's
    own ``wrapper/dists/<name>/<md5-base36(url)>/`` for the exact declared
    URL, carries the wrapper's ``<name>.zip.ok`` completion marker and the
    extracted ``gradle-<version>/lib`` matching the URL's version; when the
    project declares ``distributionSha256Sum`` the zip must be present and
    match it, else the seed is refused (nothing is ever accepted on a name
    alone, no checksum is invented). Returns a provenance record (recorded
    in gate evidence): status seeded / present / no_wrapper /
    not_in_host_cache / unverifiable / refused, with the URL, hash, source
    and what was verified. Copies, never links; the host cache is read only."""
    distribution = parse_gradle_wrapper_properties(workspace_path)
    if distribution is None:
        return {"status": "no_wrapper"}
    record: Dict[str, Any] = {"url": distribution.url, "name": distribution.name, "url_hash": distribution.url_hash,
                              "declared_sha256": distribution.sha256}
    target = os.path.join(cache_dir, "wrapper", "dists", distribution.name, distribution.url_hash)
    marker = f"{distribution.name}.zip.ok"
    extracted = f"gradle-{distribution.version}"
    if os.path.isfile(os.path.join(target, marker)) and os.path.isdir(os.path.join(target, extracted, "lib")):
        return {**record, "status": "present", "source": target}
    home = host_gradle_home or toolchain("GRADLE_USER_HOME") or os.path.join(user_home(), ".gradle")
    source = os.path.join(home, "wrapper", "dists", distribution.name, distribution.url_hash)
    if not os.path.isdir(source):
        return {**record, "status": "not_in_host_cache", "source": source}
    verified = ["url_hash_directory"]
    if not os.path.isfile(os.path.join(source, marker)):
        return {**record, "status": "unverifiable", "source": source, "reason": f"no {marker} completion marker"}
    verified.append("completion_marker")
    if not os.path.isdir(os.path.join(source, extracted, "lib")):
        return {**record, "status": "unverifiable", "source": source,
                "reason": f"no extracted {extracted}/lib for the declared version"}
    verified.append("version_directory")
    zip_path = os.path.join(source, f"{distribution.name}.zip")
    strength = "shape"  # Gradle's own layout: url-hash directory, completion marker, extracted version (no digest)
    if distribution.sha256:
        if not os.path.isfile(zip_path):
            return {**record, "status": "unverifiable", "source": source,
                    "reason": "distributionSha256Sum is declared but the host cache keeps no zip to verify"}
        actual = _sha256_of(zip_path)
        if actual != distribution.sha256:
            return {**record, "status": "refused", "source": source,
                    "reason": f"host zip sha256 {actual} != declared {distribution.sha256}"}
        verified.append("sha256")
        strength = "declared_sha256"
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.isdir(target):
            shutil.rmtree(target)
        shutil.copytree(os.path.join(source, extracted), os.path.join(target, extracted), symlinks=False)
        with open(os.path.join(target, marker), "wb") as handle:
            handle.write(b"")
    except OSError as error:
        shutil.rmtree(target, ignore_errors=True)
        return {**record, "status": "unverifiable", "source": source, "reason": f"copy failed: {error}"}
    return {**record, "status": "seeded", "source": source, "target": target, "verified": verified,
            "verification_strength": strength}


def classify_pip_offline_failure_text(combined_output: str) -> OfflineFailureKind:
    """Text-only half of `_classify_pip_offline_failure` - see
    `classify_maven_offline_failure_text`'s own docstring for why."""
    if _PIP_OFFLINE_MISSING_RE.search(combined_output):
        return OfflineFailureKind.MISSING_DEPENDENCY
    return OfflineFailureKind.ORDINARY_FAILURE


_MAVEN_MISSING_ARTIFACT_RE = re.compile(
    r"the artifact ([^\s]+) has not been downloaded"
    r"|Plugin ([^\s]+) or one of its dependencies could not be resolved"
    r"|dependency:\s*\n?\s*([^\s(]+)",
)


def maven_missing_artifact_signature(combined_output: str) -> Optional[str]:
    """Extracts the specific artifact/plugin coordinate Maven's own
    offline-mode error text names as unresolvable (e.g.
    'org.junit.jupiter:junit-jupiter:jar:5.10.2') - used ONLY to compare
    two offline failures for "materially identical missing-artifact
    evidence" (kriya/tools/validate.py's bounded-reacquisition deterministic-
    termination check), never to build a static plugin/artifact allowlist.
    Returns None if the text doesn't match any known Maven error shape -
    callers fall back to comparing `OfflineFailureKind` alone in that
    case."""
    m = _MAVEN_MISSING_ARTIFACT_RE.search(combined_output)
    if not m:
        return None
    return next((g for g in m.groups() if g), None)


# --- ADAPTIVE-DEPENDENCY-CLOSURE-001: definitive artifact absence from Maven Resolver's own cache records ------------------------------------------------------------------
# MEASURED (real contained registry-scoped acquisition, Maven 3.9 of the pinned toolchain image, 2026-12-17, run 301fb574's s1 POM and three controls):
#   not found         -> ``<a>-<v>.<ext>.lastUpdated`` holds ``<repo url>/.lastUpdated=<ms>`` and an EMPTY ``<repo url>/.error=`` per repository asked;
#   transfer failure  -> the same key with the error text (``.error=Could not transfer artifact ... status code: 403``, a host outside the registry policy);
#   timed out         -> no record at all;
#   stale record      -> a record already in the layer is TRUSTED by Maven ("not reattempted") and is left untouched (its mtime precedes the acquisition).
# The verdict is drawn from these records only (never from Maven's text, which echoes model-authored POM fields): every record of the missing coordinate must have
# been written INSIDE this acquisition's window, by repositories on the approved registry hosts, with an empty error. Maven's text may only CONFIRM which coordinate
# the offline retry still lacks; it can never establish absence.
ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES = "ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES"
MAVEN_ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES = "MAVEN_ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES"
# Why a verdict was NOT drawn (closed table; logged and kept as evidence, the stop stays the environment stop it was).
ABSENCE_INCONCLUSIVE_REASONS = frozenset({
    "ACQUISITION_NOT_COMPLETED",      # not invoked, timed out, or no exit status
    "NO_FRESH_RECORD",                # no not-found record written by this acquisition
    "STALE_RECORD",                   # a record of the coordinate predates the acquisition (Maven trusted it without asking)
    "TRANSFER_ERROR",                 # a repository answered with an error, not "not found" (network, authentication, policy refusal)
    "UNAPPROVED_REPOSITORY",          # a repository outside the approved registry hosts was consulted
    "UNCONFIRMED_COORDINATE",         # the offline retry does not name a coordinate the records prove absent
    "MODEL_TEXT_UNTRUSTWORTHY",       # the candidate's POM set makes Maven's text unattributable
    "REACTOR_COORDINATE",             # the coordinate is a module of the project's own reactor (built, never downloaded)
})
# Seconds of tolerance between the host clock (the window) and a record's own embedded timestamp (written by the container's JVM).
_ABSENCE_EMBEDDED_CLOCK_TOLERANCE_SECONDS = 120.0
_RESOLVER_RECORD_KEY_RE = re.compile(r"(https?://[^\s=]+?)/?\.(lastUpdated|error)$")


def _parse_resolver_record(text: str) -> Dict[str, Dict[str, str]]:
    """``{repository url: {"lastUpdated": ms, "error": text}}`` from one ``*.lastUpdated`` properties file (Java properties escaping of ``:``)."""
    repositories: Dict[str, Dict[str, str]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _sep, value = line.partition("=")
        key = key.replace("\\:", ":").replace("\\=", "=").strip()
        match = _RESOLVER_RECORD_KEY_RE.search(key)
        if match is None:
            continue
        repositories.setdefault(match.group(1).rstrip("/"), {})[match.group(2)] = value.replace("\\:", ":").strip()
    return repositories


def _record_coordinate(relpath: str) -> Optional[Tuple[str, str, str, str]]:
    """``(groupId, artifactId, version, file)`` of a repository-layout record path ``g/r/o/u/p/artifact/version/<file>.lastUpdated``."""
    parts = relpath.replace(os.sep, "/").split("/")
    if len(parts) < 4 or not parts[-1].endswith(".lastUpdated"):
        return None
    artifact, version = parts[-3], parts[-2]
    filename = parts[-1][: -len(".lastUpdated")]
    if not filename.startswith(f"{artifact}-{version}"):
        return None   # a metadata / plugin-prefix record, not an artifact file
    return ".".join(parts[:-3]), artifact, version, filename


def snapshot_maven_resolver_records(cache_dir: str, *, window_start: float, window_end: float) -> Dict[str, Any]:
    """The Maven Resolver records of ``cache_dir`` taken right after a registry-scoped acquisition (``window_start``..``window_end``, host clock), BEFORE any
    later offline run executes candidate code against the same writable layer. Pure data; ``maven_absence_verdict`` judges it."""
    records: List[Dict[str, Any]] = []
    for root, _dirs, files in os.walk(cache_dir):
        for name in files:
            if not name.endswith(".lastUpdated"):
                continue
            path = os.path.join(root, name)
            relpath = os.path.relpath(path, cache_dir)
            coordinate = _record_coordinate(relpath)
            if coordinate is None:
                continue
            try:
                mtime = os.path.getmtime(path)
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    repositories = _parse_resolver_record(handle.read(64 * 1024))
            except OSError:
                continue
            records.append({"relpath": relpath.replace(os.sep, "/"), "group": coordinate[0], "artifact": coordinate[1], "version": coordinate[2],
                            "file": coordinate[3], "mtime": mtime, "repositories": repositories})
    return {"window": [window_start, window_end], "records": sorted(records, key=lambda r: r["relpath"])}


def _coordinate_gav(coordinate: str) -> Optional[Tuple[str, str, str]]:
    """``g:a:v`` of a Maven coordinate as Maven prints it: ``g:a:v``, ``g:a:ext:v`` or ``g:a:ext:classifier:v``."""
    parts = coordinate.strip().split(":")
    if len(parts) < 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[-1]


def _host(url: str) -> str:
    return url.split("://", 1)[-1].split("/", 1)[0].split("@")[-1].split(":")[0].lower()


def maven_absence_verdict(snapshot: Optional[Mapping[str, Any]], acquisition: Optional[Mapping[str, Any]], offline_output: str, *,
                          approved_hosts: Sequence[str], model_text_untrustworthy: Optional[str] = None) -> Dict[str, Any]:
    """``{"verdict": ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES, "coordinates": [...], "records": [...]}`` when the acquisition proved the coordinate the offline
    retry still lacks does not exist in any approved registry; otherwise ``{"verdict": "INCONCLUSIVE", "reason": <ABSENCE_INCONCLUSIVE_REASONS>}``."""

    def inconclusive(reason: str, detail: str = "") -> Dict[str, Any]:
        return {"verdict": "INCONCLUSIVE", "reason": reason, "detail": detail}

    if (not isinstance(acquisition, Mapping) or acquisition.get("invoked") is not True or acquisition.get("timeout")
            or not isinstance(acquisition.get("returncode"), int) or not isinstance(snapshot, Mapping)):
        return inconclusive("ACQUISITION_NOT_COMPLETED")
    if model_text_untrustworthy is not None:
        return inconclusive("MODEL_TEXT_UNTRUSTWORTHY", model_text_untrustworthy)
    named = maven_missing_artifact_signature(offline_output)
    named_gav = _coordinate_gav(named) if named else None
    if named_gav is None:
        return inconclusive("UNCONFIRMED_COORDINATE", "the offline retry names no parsable coordinate")
    start, end = (float(snapshot["window"][0]), float(snapshot["window"][1]))
    own = [r for r in snapshot.get("records", ()) if (r["group"], r["artifact"], r["version"]) == named_gav]
    if not own:
        return inconclusive("NO_FRESH_RECORD", f"no resolver record for {':'.join(named_gav)}")
    approved = {host.lower() for host in approved_hosts}
    for record in own:
        if not (start - 1.0 <= record["mtime"] <= end + 1.0):
            return inconclusive("STALE_RECORD", record["relpath"])
        if not record["repositories"]:
            return inconclusive("NO_FRESH_RECORD", record["relpath"])
        for url, fields in record["repositories"].items():
            if _host(url) not in approved:
                return inconclusive("UNAPPROVED_REPOSITORY", url)
            if "error" not in fields or fields["error"] != "":
                return inconclusive("TRANSFER_ERROR", f"{url}: {fields.get('error', '<no error field>')[:300]}")
            try:
                stamped = int(fields.get("lastUpdated", "")) / 1000.0
            except ValueError:
                return inconclusive("STALE_RECORD", f"{record['relpath']}: no timestamp")
            if not (start - _ABSENCE_EMBEDDED_CLOCK_TOLERANCE_SECONDS <= stamped <= end + _ABSENCE_EMBEDDED_CLOCK_TOLERANCE_SECONDS):
                return inconclusive("STALE_RECORD", f"{record['relpath']}: stamped outside the acquisition window")
    return {"verdict": ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES, "coordinate": named, "gav": ":".join(named_gav),
            "repositories": sorted({url for r in own for url in r["repositories"]}),
            "records": [{"relpath": r["relpath"], "repositories": r["repositories"]} for r in own]}


def dependency_absence_message(absence: Dict[str, Any], descriptors: List[str], approved_hosts: Sequence[str] = ()) -> str:
    """The Developer's feedback for a candidate-owned absence: Kriya's own words from the typed verdict (never Maven's text, which echoes POM fields)."""
    ancestry = absence.get("ancestry")
    via = (f"It is required through: {' -> '.join(ancestry)} (proved by the downloaded POMs).\n" if ancestry
           else "Which declared dependency requires it is not proved by the downloaded POMs; check the dependencies this change added.\n")
    hosts = ", ".join(sorted(approved_hosts)) or "the approved registries"
    return (f"DEPENDENCY RESOLUTION FAILED for {', '.join(descriptors)} ({MAVEN_ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES}): the artifact "
            f"{absence.get('coordinate')} does not exist in the approved registries ({', '.join(absence.get('repositories') or ())} answered \"not found\"). "
            f"The build can download only from: {hosts}.\n{via}"
            "Change the POM so the build no longer needs it: depend on narrower artifacts that do not pull it in, exclude it (<exclusions>) if the code "
            "does not use it, or use a version that exists in the approved registry. Adding another <repository> does not help: only the approved "
            "registries are reachable.")


def _pom_dependencies(path: str, *, root: bool) -> Optional[List[Tuple[str, str]]]:
    """``(groupId, artifactId)`` of the ``<dependencies>`` a POM declares (never ``<dependencyManagement>``); a non-root POM's test / provided / optional
    entries are not transitive and are left out. None when the file does not parse."""
    try:
        project = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    found: List[Tuple[str, str]] = []
    for child in project:
        if _local_name(child.tag) != "dependencies":
            continue
        for dependency in child:
            if _local_name(dependency.tag) != "dependency":
                continue
            fields = {_local_name(f.tag): (f.text or "").strip() for f in dependency}
            if not root and (fields.get("scope") in ("test", "provided") or fields.get("optional") == "true"):
                continue
            if fields.get("groupId") and fields.get("artifactId"):
                found.append((fields["groupId"], fields["artifactId"]))
    return found


def maven_absence_ancestry(cache_dir: str, project_pom: str, gav: str) -> Optional[List[str]]:
    """The one shortest chain ``direct dependency -> ... -> gav`` that the cached POMs PROVE (each edge: the cached POM of the parent declares the child), or
    None when the metadata does not prove exactly one: a node cached in more than one version, a POM that does not parse, no chain, or two shortest chains."""
    group, artifact, version = gav.split(":")
    direct = _pom_dependencies(project_pom, root=True)
    if not direct:
        return None

    def cached(node: Tuple[str, str]) -> Optional[Tuple[str, str]]:
        base = os.path.join(cache_dir, *node[0].split("."), node[1])
        try:
            versions = [v for v in os.listdir(base) if os.path.isfile(os.path.join(base, v, f"{node[1]}-{v}.pom"))]
        except OSError:
            return None
        if len(versions) != 1:
            return None
        return versions[0], os.path.join(base, versions[0], f"{node[1]}-{versions[0]}.pom")

    target = (group, artifact)
    frontier: List[List[Tuple[str, str]]] = [[d] for d in dict.fromkeys(direct)]
    seen = set(dict.fromkeys(direct))
    for _depth in range(8):
        complete = [path for path in frontier if path[-1] == target]
        if complete:
            if len(complete) != 1 or len(complete[0]) < 2:
                return None
            labels = []
            for node in complete[0][:-1]:
                entry = cached(node)
                if entry is None:
                    return None
                labels.append(f"{node[0]}:{node[1]}:{entry[0]}")
            return labels + [gav]
        following: List[List[Tuple[str, str]]] = []
        for path in frontier:
            entry = cached(path[-1])
            if entry is None:
                continue
            children = _pom_dependencies(entry[1], root=False) or []
            for child in children:
                if child == target or child not in seen:
                    following.append(path + [child])
        seen.update(path[-1] for path in following)
        frontier = following
        if not frontier:
            return None
    return None


def _classify_maven_offline_failure(result: ProcessResult) -> Optional[OfflineFailureKind]:
    if result.returncode == 0 and not result.timeout:
        return None
    return classify_maven_offline_failure_text(result.stdout + result.stderr)


def _classify_pip_offline_failure(result: ProcessResult) -> Optional[OfflineFailureKind]:
    if result.returncode == 0 and not result.timeout:
        return None
    return classify_pip_offline_failure_text(result.stdout + result.stderr)


# SEC-007 (2026-09-12): acquisition's own resource authority, separate
# from whatever cpu_seconds/memory_mb a caller applies to TARGET/execution
# profiles (kriya.config.config.AutonomyConfig's own
# acquisition_cpu_seconds/acquisition_memory_mb carry the same defaults
# for validate.py's own, separately-built acquisition profiles - kept as
# plain module constants here since this module has no AutonomyConfig
# reference of its own). Confirmed live, 2026-09-11/12: a target-code
# memory cap tightened to bound hostile application execution (128MB)
# OOM-killed Maven's acquisition-phase JVM resolving a legitimately large
# transitive plugin tree when the SAME cap was reused for acquisition -
# these constants exist so that never happens for THIS module's own
# acquisition functions either.
_ACQUISITION_CPU_SECONDS = 300
_ACQUISITION_MEMORY_MB = 2048

# POSIX convention: a process killed by signal N reports exit status 128+N
# to its parent (128=no signal info available, 129..159 covers every real
# signal number) - the ONLY platform evidence available from a plain
# returncode alone, without inspecting /proc or a platform-specific wait()
# status decomposition this module doesn't otherwise need. Never asserted
# as certain (a genuine `exit(137)` call is indistinguishable from
# SIGKILL(9) this way) - reported as "likely", per OBS-005's own scope
# ("distinguishable where platform evidence permits").
_POSIX_SIGNAL_EXIT_CODE_RANGE = range(129, 160)

_logger = logging.getLogger(__name__)


def log_acquisition_outcome(
    purpose: str, goal_desc: str, *, returncode: Optional[int], timed_out: bool,
) -> None:
    """OBS-005 (2026-09-12): always records a deterministic, diagnosable
    acquisition outcome - exit code, timeout, a best-effort resource-
    termination signal, and the acquisition's own purpose/goal - so a real
    infra-level acquisition failure (an OOM-killed build-tool JVM, the
    SEC-007 incident this exists because of) leaves evidence of its own,
    not just whatever a SEPARATE authoritative offline attempt later
    reports. Takes plain `returncode`/`timed_out` values rather than a
    whole result object on purpose - shared by this module's own
    acquisition functions (which have a real `ProcessResult`) AND
    kriya/tools/validate.py's `_run_maven_cmd`/`_ensure_project_venv`
    (which build their own dict-shaped results) without either side
    needing to match the other's result TYPE, just its two relevant
    field values. Deliberately metadata-only: never logs stdout/stderr
    (verbose, not secret-shaped, but this function's job is a diagnosable
    OUTCOME SUMMARY, not a second copy of the full transcript) and never
    touches environment variables at all - there is nothing to redact
    because nothing here ever reads the environment."""
    timed_out = bool(timed_out)
    if returncode == 0 and not timed_out:
        _logger.info(f"Acquisition ({purpose}, goal={goal_desc!r}): succeeded (exit 0).")
        return
    if timed_out:
        _logger.warning(f"Acquisition ({purpose}, goal={goal_desc!r}): timed out.")
        return
    likely_signal = isinstance(returncode, int) and returncode in _POSIX_SIGNAL_EXIT_CODE_RANGE
    if likely_signal:
        _logger.warning(
            f"Acquisition ({purpose}, goal={goal_desc!r}): exited {returncode} - in the POSIX "
            f"128+signal range, likely terminated by a signal (e.g. OOM/SIGKILL), not an "
            f"ordinary tool-reported failure."
        )
        return
    _logger.warning(f"Acquisition ({purpose}, goal={goal_desc!r}): exited {returncode}.")


def _acquisition_profile(
    workspace_path: str, cache_path: str, env_allowlist: List[str],
    cpu_seconds: Optional[int] = _ACQUISITION_CPU_SECONDS, memory_mb: Optional[int] = _ACQUISITION_MEMORY_MB,
    *, registry_hosts: Sequence[str], registry_mirror: Optional[str] = None,
) -> ContainmentProfile:
    """SEC-006: `registry_hosts` is a REQUIRED keyword-only parameter, not
    a default - this module has no `AutonomyConfig` reference of its own
    (by design, see the module docstring), so it can never silently invent
    or widen registry authority on its own; every caller must pass
    whatever `AutonomyConfig.acquisition_registry_hosts` already
    authorizes. An empty sequence is accepted here (the backend itself
    fails closed on an empty `network_destinations` set) rather than
    validated twice."""
    return ContainmentProfile(
        trust_class=TrustClass.UNTRUSTED_EXECUTION,
        workspace_path=workspace_path,
        dependency_cache_paths=[cache_path],
        dependency_cache_writable=True,
        network=NetworkAuthority.DEPENDENCY_REGISTRY_ONLY,
        network_destinations=tuple(sorted(set(registry_hosts))),
        registry_mirror=registry_mirror,
        env_allowlist=env_allowlist,
        cpu_seconds=cpu_seconds,
        memory_mb=memory_mb,
    )


def _execution_profile(
    workspace_path: str, cache_path: str, env_allowlist: List[str],
    cpu_seconds: Optional[int], memory_mb: Optional[int],
) -> ContainmentProfile:
    # dependency_cache_writable=True even during EXECUTION (empirically
    # required, 2026-09-11): Maven writes internal lock/bookkeeping files
    # into its local repo directory even for a read-mostly offline
    # `validate`/`-o` run - a read-only mount fails with "Read-only file
    # system" on that lock file, not a security-meaningful write. This does
    # NOT reopen "smuggle in new dependencies" - network=DENIED already
    # makes that impossible regardless of mount mode; a writable mount here
    # can only rewrite bookkeeping around content acquisition already
    # legitimately cached.
    return ContainmentProfile(
        trust_class=TrustClass.UNTRUSTED_EXECUTION,
        workspace_path=workspace_path,
        dependency_cache_paths=[cache_path],
        dependency_cache_writable=True,
        network=NetworkAuthority.DENIED,
        env_allowlist=env_allowlist,
        cpu_seconds=cpu_seconds,
        memory_mb=memory_mb,
    )


# --- Maven ---

def maven_acquire_dependencies(
    workspace_path: str, cache_path: str, *, controller: ProcessController,
    containment_backend: ContainmentBackend, registry_hosts: Sequence[str],
    timeout: int = 600, env_allowlist: Optional[List[str]] = None, registry_mirror: Optional[str] = None,
) -> ProcessResult:
    """Phase 1: `mvn dependency:go-offline` populates `cache_path` (mounted
    as Maven's own local repository at MAVEN_CACHE_MOUNT by
    OCIContainmentBackend's own image/cache-path detection) - real,
    registry-scoped network access (SEC-006: `registry_hosts` is the ONLY
    source of destination authority - the caller's own
    `AutonomyConfig.acquisition_registry_hosts`, never inferred here),
    still fully filesystem/process-contained. Does NOT guarantee every
    subsequent offline build will succeed (a plugin invoked only during a
    later lifecycle phase, e.g. `package`, may not be resolved by
    `dependency:go-offline` alone) - that is `maven_execute_offline`'s own
    `OfflineFailureKind.MISSING_DEPENDENCY` evidence to surface, not
    something this phase can guarantee away."""
    profile = _acquisition_profile(workspace_path, cache_path, env_allowlist or [], registry_hosts=registry_hosts, registry_mirror=registry_mirror)
    result = controller.run(
        ["mvn", "-B", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", "dependency:go-offline"],
        cwd=workspace_path, timeout=timeout,
        containment_profile=profile, containment_backend=containment_backend,
    )
    # SEC-006: raises RegistryAcquisitionSetupError before this function
    # ever returns a value if the acquisition container's own trusted
    # setup (firewall/proxy/IPv6/privilege-drop) failed - never let that
    # be mistaken for an ordinary `mvn` failure.
    finalize_registry_acquisition_result(result)
    log_acquisition_outcome("maven", "mvn dependency:go-offline", returncode=result.returncode, timed_out=result.timeout)
    return result


def maven_execute_offline(
    workspace_path: str, cache_path: str, goals: List[str], *, controller: ProcessController,
    containment_backend: ContainmentBackend, timeout: int = 300,
    env_allowlist: Optional[List[str]] = None, cpu_seconds: Optional[int] = None, memory_mb: Optional[int] = None,
) -> DependencyExecutionOutcome:
    """Phase 2: `mvn -o <goals>` (offline flag) - network=DENIED, using
    only what acquisition already cached. A missing dependency/plugin
    produces `OfflineFailureKind.MISSING_DEPENDENCY` (Maven's own offline-
    mode error text), never a silent fallback to network access."""
    profile = _execution_profile(workspace_path, cache_path, env_allowlist or [], cpu_seconds, memory_mb)
    result = controller.run(
        ["mvn", "-B", "-o", f"-Dmaven.repo.local={MAVEN_CACHE_MOUNT}", *goals],
        cwd=workspace_path, timeout=timeout,
        containment_profile=profile, containment_backend=containment_backend,
    )
    return DependencyExecutionOutcome(result=result, offline_failure_kind=_classify_maven_offline_failure(result))


# --- Python ---

def python_acquire_dependencies(
    workspace_path: str, requirements_path: str, cache_path: str, *, controller: ProcessController,
    containment_backend: ContainmentBackend, registry_hosts: Sequence[str],
    timeout: int = 600, env_allowlist: Optional[List[str]] = None,
) -> ProcessResult:
    """Phase 1: `pip download` into `cache_path` (mounted at pip's own
    cache location by OCIContainmentBackend). Prefers wheels only
    (`--only-binary=:all:`) so arbitrary sdist build_backend hooks are
    never executed during acquisition; a package with no wheel available
    falls back to a plain download (which MAY execute its own build
    backend as part of producing a downloadable artifact) - that fallback
    attempt still runs through the exact same containment as every other
    untrusted command here (filesystem/process-contained throughout,
    registry-scoped network access only because this IS the acquisition
    phase - SEC-006: `registry_hosts` is the ONLY source of destination
    authority, never inferred here), never "trusted" and never
    uncontained, per this module's own docstring."""
    profile = _acquisition_profile(workspace_path, cache_path, env_allowlist or [], registry_hosts=registry_hosts)
    wheels_only = controller.run(
        ["python3", "-m", "pip", "download", "--dest", PIP_CACHE_MOUNT, "--only-binary=:all:", "-r", requirements_path],
        cwd=workspace_path, timeout=timeout,
        containment_profile=profile, containment_backend=containment_backend,
    )
    finalize_registry_acquisition_result(wheels_only)
    log_acquisition_outcome("python", "pip download --only-binary=:all:", returncode=wheels_only.returncode, timed_out=wheels_only.timeout)
    if wheels_only.returncode == 0:
        return wheels_only
    fallback = controller.run(
        ["python3", "-m", "pip", "download", "--dest", PIP_CACHE_MOUNT, "-r", requirements_path],
        cwd=workspace_path, timeout=timeout,
        containment_profile=profile, containment_backend=containment_backend,
    )
    finalize_registry_acquisition_result(fallback)
    log_acquisition_outcome("python", "pip download (fallback, sdist allowed)", returncode=fallback.returncode, timed_out=fallback.timeout)
    return fallback


_PYDEPS_TARGET_DIR = ".kriya_pydeps"


def python_execute_offline(
    workspace_path: str, cache_path: str, requirements_path: str, command: List[str], *,
    controller: ProcessController, containment_backend: ContainmentBackend, timeout: int = 300,
    env_allowlist: Optional[List[str]] = None, cpu_seconds: Optional[int] = None, memory_mb: Optional[int] = None,
) -> DependencyExecutionOutcome:
    """Phase 2: installs from the local cache only (`--no-index
    --find-links`) then runs `command` - both steps network=DENIED. A
    missing wheel surfaces as `OfflineFailureKind.MISSING_DEPENDENCY`
    (pip's own offline-mode error text) from the install step; `command`
    itself only runs if the offline install succeeded.

    Installs with `--target <workspace>/.kriya_pydeps`, NOT a plain `pip
    install` into the container's own site-packages (empirically required,
    2026-09-11): `OCIContainmentBackend.prepare()` runs EACH
    `controller.run()` call in its OWN fresh, `--rm`-torn-down container -
    a package installed into that ephemeral container's filesystem is gone
    before the next `controller.run()` call (running `command`) ever
    starts. `--target` writes into the workspace bind mount instead, which
    (unlike the container's own rootfs) is the one thing that actually
    persists across the two separate container invocations - `command`
    itself is wrapped in a `/bin/sh -c` invocation that prepends
    `PYTHONPATH` so it can find what was installed there."""
    profile = _execution_profile(workspace_path, cache_path, env_allowlist or [], cpu_seconds, memory_mb)
    install_result = controller.run(
        [
            "python3", "-m", "pip", "install", "--no-index", "--find-links", PIP_CACHE_MOUNT,
            "--target", _PYDEPS_TARGET_DIR, "-r", requirements_path,
        ],
        cwd=workspace_path, timeout=timeout,
        containment_profile=profile, containment_backend=containment_backend,
    )
    install_failure = _classify_pip_offline_failure(install_result)
    if install_failure is not None:
        return DependencyExecutionOutcome(result=install_result, offline_failure_kind=install_failure)

    wrapped_command = [
        "/bin/sh", "-c",
        f"PYTHONPATH={_PYDEPS_TARGET_DIR}:$PYTHONPATH {shlex.join(command)}",
    ]
    run_result = controller.run(
        wrapped_command, cwd=workspace_path, timeout=timeout,
        containment_profile=profile, containment_backend=containment_backend,
    )
    return DependencyExecutionOutcome(result=run_result, offline_failure_kind=None)

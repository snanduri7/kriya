"""Deterministic error-text parsing that grounds a Quality Gate failure in real source locations/files before it reaches the retry loop or the model - environment-failure classification, error-location/search-term extraction, and Failure construction. Extracted from kriya/workflow/workflow.py (2026-08-11 modularization)."""

import hashlib
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Collection, Dict, Iterable, List, Optional, Tuple
from xml.etree import ElementTree

import yaml

from kriya.workflow.failure import Failure, FileLocation
from kriya.workflow.generation_manifest import FileRole, classify_file_role
from kriya.workflow.worktree import candidate_member_paths

logger = logging.getLogger(__name__)


_ERROR_COORDINATE_PATTERN = re.compile(
    r"\b([a-zA-Z][\w]*(?:\.[a-zA-Z][\w-]*)+):([a-zA-Z][\w-]*)(?::[\w.-]+)?\b"
)


# javac's "cannot find symbol" shape specifically for a failed import
# resolution: "symbol:   class X" followed by "location: package Y" (as
# opposed to "location: class Y", which is javac's shape for a symbol used
# but never imported at all - not an import-path mistake, nothing to
# usefully search for). [X,Y] is a bounded gap so this only matches the two
# lines actually adjacent in real javac output, never spans unrelated error
# blocks.
_ERROR_UNRESOLVED_IMPORT_PATTERN = re.compile(
    r"symbol:\s*class\s+(\w+)[\s\S]{0,80}?location:\s*package\s+([\w.]+)"
)

# The "location: class Y" sibling of the pattern above - this comment
# previously called it "not an import-path mistake, nothing to usefully
# search for", which undersold it: found live, 2026-08-22 (ignite_qpid_
# protocol milestone 3/4), this exact shape (symbol: class Protocol,
# location: class com.example.App) is precisely what a CROSS-PACKAGE
# reference to an already-existing class looks like from javac's own
# perspective. See find_cross_package_symbol_mismatch() below for how it's
# used - a use-site error with a real, findable candidate elsewhere under a
# different package is a definitive signal, not a guess.
_ERROR_USE_SITE_MISSING_SYMBOL_PATTERN = re.compile(
    r"symbol:\s*class\s+(\w+)[\s\S]{0,80}?location:\s*class\s+([\w.]+)"
)


# Maven prints these two lines at the end of EVERY build, success or failure,
# and their values (build duration, wall-clock timestamp) differ on every
# single invocation even when the underlying failure is byte-for-byte
# identical otherwise - confirmed live: a real, repeated exception (Qpid's
# SystemLauncher.startup() UnsupportedOperationException) never matched
# itself across 3 consecutive identical failures, because
# extract_error_search_terms found no Maven groupId:artifactId coordinate in
# it (it's a plain Java stack trace) and the code fell back to comparing the
# ENTIRE raw error text - these two always-different lines alone were enough
# to defeat that comparison every time, permanently blocking the repeated-
# failure-triggered live lookup for this whole class of error.
_BUILD_TIMING_NOISE_PATTERNS = (
    re.compile(r"^\[INFO\] Total time:.*$", re.MULTILINE),
    re.compile(r"^\[INFO\] Finished at:.*$", re.MULTILINE),
)

# FAILURE-SIGNATURE-RUN-NOISE-001: values that differ between runs of the same
# failure (or shift with an edit), replaced by a fixed token, not removed, so
# the surrounding text keeps its shape. PRD-036 rc7 matrix trial 1 (C8): an identical pytest
# failure (same test, same line, same ValueError) got a new signature on
# every attempt only because pytest printed `<inventory.Inventory object at
# 0x10b1b7b10>`, so every repeat looked like a new failure family, reset the
# targeted and fallback budgets, and kept the retry loop on the primary until
# the global ceiling.
_RUN_NOISE_PATTERNS = (
    (re.compile(r"\b0x[0-9a-fA-F]{4,}\b"), "0x?"),  # Python object addresses
    (re.compile(r"(\b[A-Za-z_$][\w$]*)@[0-9a-f]{4,8}\b"), r"\1@?"),  # Java identity hash codes
    (re.compile(r"\bin \d+(?:\.\d+)?s\b"), "in ?s"),  # pytest/unittest elapsed time
    (re.compile(r"\(\d+:\d{2}:\d{2}\)"), "(?:?:?)"),  # pytest's (h:mm:ss) elapsed time
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE), "<uuid>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<timestamp>"),
    (re.compile(r"\btmp[a-z0-9_]{8}\b"), "tmp?"),  # Python tempfile names
    (re.compile(r"\b(pid|PID)([ =:]+)\d+\b"), r"\1\2?"),
    # A gate runs in a view whose directory name no earlier view had (kriya/tools/gate_view.py): output that names it (a pytest rootdir, a traceback path) is the same failure under another name.
    (re.compile(r"/gate-views/view-[0-9a-f]+(?:-\d+)?"), "/gate-views/<view>"),
    # Line numbers an edit shifts (PRD-036 rc8 matrix trial 2, C10): the same
    # defect moved from line 10 to 12, 14, 16 as the model added lines.
    # Structured Java evidence already keeps basenames only (see below).
    (re.compile(r"(\.[A-Za-z]\w*):\d+(?::\d+)?\b"), r"\1:?"),  # x.py:23, x.rb:12:5
    (re.compile(r"\bline \d+\b"), "line ?"),  # File "x.py", line 7 / x.py line 10
)

# A static rule violation is "[<check>] <path> ..." (static_checks.run_static_checks).
_STATIC_RULE_IDENTITY_PATTERN = re.compile(r"\[([\w-]+)\]\s+(\S+)")


def _normalize_run_noise(text: str) -> str:
    for pattern, token in _RUN_NOISE_PATTERNS:
        text = pattern.sub(token, text)
    return text


_BUILD_WRAPPER_COORDINATES = {
    "org.apache.maven.plugins:maven-compiler-plugin",
    "org.apache.maven.plugins:maven-surefire-plugin",
    "org.codehaus.mojo:exec-maven-plugin",
}

_JAVAC_DIAGNOSTIC_PATTERN = re.compile(
    r"\.java:\[\d+,\d+\]\s*([^\n]+)"
)
_JAVAC_DETAIL_PATTERN = re.compile(
    r"^[ \t]*(?:\[ERROR\][ \t]*)?"
    r"(symbol|location|required|found|reason):\s*([^\n]+)$",
    re.MULTILINE,
)
_EXCEPTION_CAUSE_PATTERN = re.compile(
    r"^[ \t]*(?:\[ERROR\][ \t]*)?"
    r"(?:Exception in thread \"[^\"]+\"\s+|Caused by:\s*)?"
    r"(?:class\s+)?([\w.$]+(?:Exception|Error))(?::\s*(.*))?$",
    re.MULTILINE,
)


_JVM_STARTUP_FAILURE_MARKERS = (
    "Error occurred during initialization of VM",
    "Unrecognized VM option",
    "Unrecognized option:",
    "Could not create the Java Virtual Machine",
)


# "getSubject is not supported" is the JDK's OWN UnsupportedOperationException
# message from javax.security.auth.Subject.getSubject() - an API tied to the
# Security Manager, which JEP 486 permanently removed in JDK 24+ - not a
# message any particular library formats itself, so this marker fires for ANY
# dependency that still calls that now-forbidden API, not just the one that
# first surfaced it. First confirmed live, 2026-08-07 (ignite_qpid_person,
# immediately after the _strip_jdk_incompatible_jvm_flags fix started
# correctly removing the now-forbidden -Djava.security.manager=allow flag on a
# resolved JDK 26 target): Qpid Broker-J's own internal logging
# (AbstractMessageLogger.getLogActor()) called Subject.getSubject() and
# crashed on this instead, regardless of whether that flag was present or
# absent - a genuine library-version-vs-JDK-24+ incompatibility, not a code
# defect either way, and distinct enough from a plain VM-startup-flag crash
# (_JVM_STARTUP_FAILURE_MARKERS above) to warrant its own, more specific
# message rather than the generic "JVM flag unsupported" one. Without this,
# the retry loop burned two full attempts trying to code-fix it - both
# correctly concluding (per skill rule) that the flag shouldn't be re-added,
# both still hitting the identical crash anyway - before ever escalating past
# it.
_JDK24_SECURITY_MANAGER_API_MARKER = "getSubject is not supported"


# Only matches the specific "Failed to invoke/execute ...: [Errno 2] No such
# file or directory: '<name>'" wrapper PolymorphicValidator itself produces
# when a subprocess.run() call can't find the launched executable at all
# (kriya/tools/validate.py's run_compile_check/run_app) - deliberately NOT a
# bare "No such file or directory" substring match anywhere in captured
# output, which a generated app's own legitimate (code-fixable)
# FileNotFoundError could also produce in a traceback.
_MISSING_EXECUTABLE_PATTERN = re.compile(
    r"Failed to (?:invoke|execute)[^:]*:\s*\[Errno 2\] No such file or directory: '([^']+)'"
)


# PRV-17 (2026-09-03): Python's own "package genuinely missing from the
# verification interpreter" shape - the interpreter-resolution analogue of
# _MISSING_EXECUTABLE_PATTERN above. Matches either the modern
# `ModuleNotFoundError: No module named 'x'` form or the bare `No module
# named 'x'`/`No module named x` text a caught ImportError's str() can
# also produce. Deliberately NOT itself a verdict that this is unfixable -
# `customers_project.settings` matches this exact shape just as easily as
# `django` does, and the former is ordinary project code the Developer
# must still write; _classify_missing_module_environment_failure below is
# what tells the two apart, using the SAME "does a legal repair path
# already exist" question _detect_missing_build_manifest (this module's
# Java/Maven sibling) already answers for a missing pom.xml/build.gradle.
_MISSING_MODULE_PATTERN = re.compile(
    r"ModuleNotFoundError:\s*No module named ['\"]([\w.]+)['\"]"
    r"|No module named ['\"]?([\w.]+)['\"]?"
)


def extract_missing_project_local_python_module(
    error_text: str, *, known_files: Iterable[str],
) -> Optional[str]:
    """Returns the dotted module name when error_text shows Python's
    ModuleNotFoundError/ImportError shape AND the missing module's top-level
    package is project-local (already a known file/package this same
    candidate - or a sibling subtask's own established output - is
    responsible for), e.g. 'customers_project.settings' resolving to
    customers_project/settings.py. Returns None both when no missing-module
    pattern matches at all, and when the top-level name is NOT project-local
    (that second case is _classify_missing_module_environment_failure's own
    question, not this function's - the two are deliberately asked
    separately so a caller can act on "this IS project-local" without
    duplicating the pattern match/known-files lookup).

    Runtime-Evidence Plan Repair (2026-09-04, PRV-17 Run 13): the grounding
    query kriya/workflow/attempt.py's managed-service verification path uses
    to name WHICH logical artifact a runtime traceback proves is missing,
    once classify_environment_failure() has already ruled out an external-
    dependency explanation - see that module's own docstring for the full
    incident (myproject.wsgi never planned by any subtask)."""
    match = _MISSING_MODULE_PATTERN.search(error_text)
    if not match:
        return None
    module_name = match.group(1) or match.group(2)
    if not module_name:
        return None
    top_level = module_name.split(".")[0]
    known = list(known_files)
    known_module_names = {os.path.splitext(os.path.basename(f))[0] for f in known}
    known_package_dirs = {f.split("/", 1)[0] for f in known if "/" in f}
    if top_level in known_module_names or top_level in known_package_dirs:
        return module_name
    return None


def _classify_missing_module_environment_failure(
    error_text: str, *, worktree_path: str, known_files: Iterable[str],
) -> Optional[str]:
    """Returns a human-readable environment/dependency-failure description
    when error_text names a Python module that (a) is not project-local
    code this same candidate is supposed to write, AND (b) has no legal
    manifest (requirements.txt or pyproject.toml) this candidate could add
    it to - the two conditions together mean no amount of source-file
    repair can ever make the import succeed, mirroring
    _detect_missing_build_manifest's exact "manifest exists -> legally
    repairable, stay in the ordinary retry loop; manifest genuinely absent
    -> nothing to route to" reasoning for Java/Maven, generalized to
    Python's two real manifest shapes. None (never an environment failure)
    whenever either condition doesn't hold - in particular, a manifest
    merely not YET declaring the missing package is still a legal repair
    path (the Developer can add a line to it), not a reason to stop."""
    match = _MISSING_MODULE_PATTERN.search(error_text)
    if not match:
        return None
    module_name = match.group(1) or match.group(2)
    if not module_name:
        return None
    if extract_missing_project_local_python_module(error_text, known_files=known_files) is not None:
        # Project-local (e.g. 'customers_project.settings' resolving to
        # customers_project/settings.py, or a Django app package this
        # candidate itself owns) - ordinary code-repair territory, not an
        # environment problem.
        return None
    if os.path.exists(os.path.join(worktree_path, "requirements.txt")):
        return None
    if os.path.exists(os.path.join(worktree_path, "pyproject.toml")):
        return None
    return (
        f"Python module '{module_name}' is not available to the verification "
        "environment and no dependency manifest (requirements.txt or "
        "pyproject.toml) exists for this candidate to declare it in - not a "
        "code defect regeneration can fix; the interpreter running Quality "
        "Gates genuinely cannot import this package."
    )


def classify_environment_failure(
    error_text: str, *, worktree_path: Optional[str] = None, known_files: Iterable[str] = (),
) -> Optional[str]:
    """Returns a short, human-readable description if error_text shows a failure
    class no amount of code regeneration can ever fix - a JVM crashing during its
    own startup (before any generated code runs, e.g. a startup flag unsupported
    by the actually-resolved JDK) or a build/run tool binary missing from PATH
    entirely (e.g. Maven not installed). Distinguishing these lets the Quality
    Gates retry loop stop burning its retry budget re-generating code for a
    problem that was never a code defect - confirmed as a real, wasteful gap
    during golden-use-case validation: the same JVM-startup crash (a flag correct
    for JDK 17.0.10 became fatal under JDK 26, which removed the Security Manager
    entirely) recurred identically across 3 real retry attempts before a human
    had to intervene, and Kriya had no way to recognize it wasn't a code bug.

    worktree_path/known_files (PRV-17, 2026-09-03) are optional and used only
    by the Python missing-external-package check below - every other check in
    this function is pure text matching and ignores them. Omitting worktree_path
    (the default) skips that one check entirely rather than guessing, matching
    every existing caller's behavior unchanged."""
    for marker in _JVM_STARTUP_FAILURE_MARKERS:
        if marker in error_text:
            return (
                f"JVM failed during its own startup ('{marker}') - not a code "
                "defect, most likely a JVM flag unsupported by the actually-"
                "resolved Java version (see `kriya doctor`)."
            )
    if _JDK24_SECURITY_MANAGER_API_MARKER in error_text:
        return (
            "A dependency on the classpath calls a JDK Security-Manager-era API "
            "(Subject.getSubject()) that throws UnsupportedOperationException once "
            "the Security Manager is permanently removed (JEP 486, JDK 24+) - not "
            "a code defect, and not fixable by adding or omitting "
            "-Djava.security.manager=allow either way (that flag is itself "
            "forbidden on this JDK range). A genuine library-version vs. JDK 24+ "
            "incompatibility - resolve with a newer release of that dependency "
            "known to support JDK 24+, or by targeting an older JDK."
        )
    m = _MISSING_EXECUTABLE_PATTERN.search(error_text)
    if m:
        return (
            f"Required build/run tool '{m.group(1)}' was not found on PATH - "
            "not a code defect, the toolchain itself is missing or misconfigured."
        )
    if worktree_path is not None:
        missing_module_failure = _classify_missing_module_environment_failure(
            error_text, worktree_path=worktree_path, known_files=known_files,
        )
        if missing_module_failure:
            return missing_module_failure
    return None


def _normalize_error_for_repeat_detection(error_text: str) -> str:
    """Strips known non-deterministic per-run noise (Maven's own build-timing
    lines, then object addresses, identity hash codes and elapsed times)
    before unstructured error text is hashed as a repeated-failure
    signature."""
    normalized = error_text
    for pattern in _BUILD_TIMING_NOISE_PATTERNS:
        normalized = pattern.sub("", normalized)
    return _normalize_run_noise(normalized)


def build_failure_signature(failure_type: str, error_text: str) -> Tuple[str, Any]:
    """Content-local identity for retry budgets and repeated-failure checks.

    Public artifact coordinates are intentionally not the identity: Maven's
    compiler/exec plugin wrapper appears around many unrelated source/runtime
    defects and previously collapsed them into one run-global failure. Prefer
    stable validator evidence with dynamic line numbers removed; hash the
    normalized local text only when no structured diagnostic is available.
    """
    if failure_type == "static_rule_violation":
        # The check and the file it names are the identity; the offending
        # line's number and text change with every regeneration.
        static_rule = _STATIC_RULE_IDENTITY_PATTERN.search(error_text)
        if static_rule:
            return failure_type, ("static_rule", static_rule.group(1), static_rule.group(2))
    locations = tuple(sorted({name for name, _ in extract_error_source_locations(error_text)}))
    javac_diagnostics = tuple(sorted({
        " ".join(message.split())
        for message in _JAVAC_DIAGNOSTIC_PATTERN.findall(error_text)
    }))
    if javac_diagnostics:
        javac_details = tuple(sorted({
            (label, " ".join(value.split()))
            for label, value in _JAVAC_DETAIL_PATTERN.findall(error_text)
        }))
        return failure_type, (locations, "javac", javac_diagnostics, javac_details)

    exception_causes = [
        (exception_type, _normalize_run_noise(" ".join((message or "").split())))
        for exception_type, message in _EXCEPTION_CAUSE_PATTERN.findall(error_text)
    ]
    if exception_causes:
        # The deepest cause is normally last, after build-tool wrapper
        # exceptions. Keep locations by basename but not line number so an
        # edit that shifts a stack frame by one line remains the same failure.
        return failure_type, (locations, "exception", exception_causes[-1])

    normalized = _normalize_error_for_repeat_detection(error_text)
    digest = hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()
    return failure_type, (locations, "digest", digest)


def extract_error_search_terms(
    error_text: str,
    exclude_coordinates: Optional[Iterable[str]] = None,
    dependency_coordinates: Optional[Iterable[str]] = None,
) -> List[str]:
    """Extracts safe search terms from Quality Gate error/output text for
    error-triggered live lookup (kriya/workflow/workflow.py's Developer retry
    loop) - restricted to well-known, publicly-referenceable Maven/Gradle-style
    artifact coordinates (groupId:artifactId, e.g. "org.codehaus.mojo:exec-maven-
    plugin") found IN the error text. This is a hard, code-enforced boundary, not
    a prompt instruction: never the raw error/stack-trace text itself (which can
    contain project-specific class/variable/file names), never goal/design/code
    text - the same principle as the existing extract_library_versions()-based
    goal/design-stage live lookup.

    exclude_coordinates filters out matches that are technically present but
    useless as a search target - confirmed live as a real bug: Maven's own build
    banner (`[INFO] ----------------< groupId:artifactId >-----------------`,
    printed at the start of every single build, success or failure) matches this
    exact coordinate shape, so without exclusion a project's own made-up
    artifact ID gets treated as a genuine third-party library worth searching
    for, wasting a real repeated-failure live-lookup recovery attempt on a term
    that can never find anything useful. Callers pass the workspace's own
    pom.xml coordinate (get_pom_own_coordinate()) here.

    dependency_coordinates covers two failure shapes without widening the
    egress boundary. The first was confirmed live during golden-use-case
    validation: "wrong import path within a library the project already,
    legitimately depends on" (e.g. writing
    `import org.apache.ignite.cache.IgniteCache;` when the class actually
    lives at the top-level `org.apache.ignite` package). Unlike a missing-
    dependency error, javac's diagnostic for this has no groupId:artifactId
    coordinate anywhere in it - just "symbol: class X" / "location: package
    Y" - so without this, such a failure yields zero terms and the repeated-
    failure trigger has nothing to search for, no matter how many times it
    recurs identically. Matched safely, same trust boundary as the rest of
    this function: Y (the WRONG package javac tried and failed to resolve)
    only becomes a search term if its dot-prefix matches the groupId of one
    of the caller-supplied dependency_coordinates - i.e. only for a class
    that demonstrably belongs to a library already declared as a real
    project dependency, never an arbitrary/private symbol name. Pass
    get_pom_dependencies() here. The second is an exception whose package
    begins with a declared dependency's groupId. Only the already-declared
    coordinate is emitted for that case—not the exception class or message—so
    an application stack locator can suppress an irrelevant Maven wrapper
    without sending any project diagnostic text. The outbound public-catalog
    gate still decides whether that coordinate may leave the machine."""
    seen = set()
    terms = []
    exclude = set(exclude_coordinates) if exclude_coordinates else set()
    has_source_evidence = bool(extract_error_source_locations(error_text))
    for m in _ERROR_COORDINATE_PATTERN.finditer(error_text):
        term = f"{m.group(1)}:{m.group(2)}"
        if term in _BUILD_WRAPPER_COORDINATES and has_source_evidence:
            # A real source/stack locator proves the Maven plugin is only the
            # execution wrapper around application evidence. Searching for the
            # wrapper is safe but irrelevant and wastes the one lookup shot.
            continue
        if term not in seen and term not in exclude:
            seen.add(term)
            terms.append(term)

    if dependency_coordinates:
        for symbol, wrong_package in _ERROR_UNRESOLVED_IMPORT_PATTERN.findall(error_text):
            for coord in dependency_coordinates:
                group_id = coord.split(":", 1)[0]
                if wrong_package == group_id or wrong_package.startswith(group_id + "."):
                    term = f"{coord} {symbol}"
                    if term not in seen and term not in exclude:
                        seen.add(term)
                        terms.append(term)
                    break
        for exception_type, _message in _EXCEPTION_CAUSE_PATTERN.findall(error_text):
            exception_package, _, _exception_name = exception_type.rpartition(".")
            for coord in dependency_coordinates:
                group_id = coord.split(":", 1)[0]
                if exception_package == group_id or exception_package.startswith(group_id + "."):
                    term = coord
                    if term not in seen and term not in exclude:
                        seen.add(term)
                        terms.append(term)
                    break
    return terms


_ERROR_LOCATION_PATTERN = re.compile(
    r"(?P<jc_file>[\w./\\-]+\.java):\[(?P<jc_line>\d+),\d+\]"      # javac compile-error shape: File.java:[line,col]
    r"|\((?P<jt_file>[\w.-]+\.java):(?P<jt_line>\d+)\)"            # Java stack-trace shape: (File.java:line)
    r"|Syntax error in (?P<py_file>[\w./\\-]+\.py) line (?P<py_line>\d+):"  # PolymorphicValidator's Python SyntaxError shape
    # Native CPython syntax-error report (`python -m py_compile`, or the final frame of an import-time
    # traceback): `File "x.py", line N` ENDS the line (a runtime frame continues with `, in <name>`),
    # then 0-4 indented source/caret lines, then a SyntaxError-family exception line. Anchored on that
    # whole sequence so an ordinary traceback frame is never read as a syntax-error location.
    r'|File "(?P<pc_file>[^"\r\n]+\.py)", line (?P<pc_line>\d+)[ \t]*\r?\n'
    r"(?:[ \t]+[^\r\n]*\r?\n){0,4}(?=(?:Syntax|Indentation|Tab)Error:)"
    # py_compile's OTHER native report (measured on CPython 3.10, 3.12 and 3.14): IndentationError and TabError print ONE
    # line with no trailing newline, `Sorry: IndentationError: <msg, may say "on line 1"> (x.py, line N)`. The location is
    # the LAST parenthesised `(x.py, line N)`, which must end the line - never a `line N` inside the message.
    r"|Sorry: (?:Syntax|Indentation|Tab)Error: [^\r\n]*\((?P<ps_file>[^()\r\n\"]+\.py), line (?P<ps_line>\d+)\)"
    r"(?=[ \t]*(?:\r?\n|\Z))"
    # MAVEN-CHECKSTYLE-PARSE-NO-DIAGNOSTICS-001: checkstyle's parser report of a Java syntax error (it runs before javac, so javac never locates it):
    # `IllegalStateException occurred while parsing file <path>.java. <line>:<col>: <parser message>` - measured with maven-checkstyle-plugin 3.6.0.
    r"|IllegalStateException occurred while parsing file (?P<cs_file>[^\r\n]+?\.java)\. (?P<cs_line>\d+):\d+: "
)


def extract_error_source_locations(error_text: str) -> List[Tuple[str, int]]:
    """Extracts (filename, line_number) pairs from compiler error text via
    javac's own universal locator shape (`File.java:[line,col]`) - deliberately
    generic, not tied to any specific error MESSAGE (unlike
    extract_error_search_terms()'s coordinate/wrong-import patterns, which each
    needed their own new regex the first time that error shape was actually
    hit live). Every javac diagnostic - incompatible types, cannot find symbol,
    missing return, wrong argument count, all of them - carries this same
    locator, so this one mechanism covers the whole family without needing to
    anticipate each message shape in advance. Returns the bare basename
    referenced in the error text (which may be an absolute worktree path,
    e.g. '.../worktree/src/main/java/com/example/Foo.java:[91,79]') - callers
    resolve it against the known written-files list.

    ALSO recognizes a JUnit/JVM stack trace's own locator shape
    ('at pkg.Class.method(File.java:60)') - confirmed live, 2026-08-07
    (kriya-protocol-parser-app): a real test failure (BufferUnderflowException
    in a hand-rolled binary parser's decode()) carried this exact file:line
    precision, but the compile-error-only regex never recognized it, so this
    failure class got zero source-line grounding and no anchored-edit
    preference - unlike a compile error with the identical kind of precision,
    just a different textual shape. The model's own fix-analysis correctly
    diagnosed the bug but, with no precise anchor to patch against, fell back
    to full-file regeneration and reintroduced an equivalent bug - the exact
    failure mode _build_error_source_context/anchored-edit preference exists
    to prevent, just never wired up for this shape.

    ALSO recognizes PolymorphicValidator.run_compile_check()'s own Python
    SyntaxError shape ('Syntax error in greet.py line 6: ... (invalid
    syntax)', kriya/tools/validate.py) - confirmed live, 2026-08-13
    (python_greeter, reproduced identically across two separate eval-harness
    runs): the SAME "no anchor -> full-file regeneration -> stated fix gets
    lost in the rewrite" failure mode as the JVM-stack-trace gap above, this
    time for every Python goal rather than one specific JVM shape - a model
    (glm-4.7-flash) correctly diagnosed a one-line fix in its own FIX ANALYSIS
    text on 4 consecutive retries and never once implemented it, because it
    was never shown the exact broken line and never asked to prefer a small
    anchored patch over rewriting the whole file. Purely local: reads real
    source lines from the worktree to show the LOCAL model, in the SAME
    prompt-building path a compile error already uses - not related to, and
    does not touch, extract_error_search_terms()'s separate, narrowly-scoped
    live-lookup mechanism (a hard-coded Maven/Gradle-coordinate-only regex
    that never sees raw error/stack-trace text at all, by design - see its
    own docstring). ALSO recognizes the native CPython syntax-error reports
    that contained `py_compile` emits raw - P-A (S7, 2026-10-25): the host
    branch that normalized them to the 'Syntax error in ...' shape is gone once
    containment is mandatory. Two shapes: the 'File "x.py", line N' +
    source/caret + 'SyntaxError: ...' frame (pc_*; a frame only counts when it
    ends at the line number and a SyntaxError-family line follows, so runtime
    traceback frames 'line N, in <fn>' are never syntax-error locations), and
    py_compile's one-line 'Sorry: IndentationError: ... (x.py, line N)' (ps_*;
    the location is the trailing parenthesised group, never a 'line N' inside
    the message). All location shapes share this one function/return
    contract; a match's file/line comes from whichever alternative's named
    groups matched (jc_*/jt_*/py_*/pc_*/ps_* for the compile/stack-trace/
    Python-normalized/Python-native-frame/Python-native-Sorry shapes
    respectively) - named rather than positional groups specifically
    so a future fourth shape doesn't need to renumber every existing one."""
    seen = set()
    locations: List[Tuple[str, int]] = []
    for basename, line, offset in error_source_location_matches(error_text):
        # RUN6-WARNING-LOCATOR-SCOPE-001 (B1 run 6, MEASURED): a location Maven reports on a `[WARNING]` line is not a failure location. Run 6's compile failed on
        # ONE error (ConfigUtils.java:[437,21]); the deprecation warning the goal itself causes at a caller (HttpTransporterUtils.java:[418,43]) was read as a second
        # failure location, and scope recovery pulled that caller into the failing unit. A warning stays in the message the Developer reads; it never becomes a
        # location that grounds a repair target, an attribution or a scope revision. The same rule as the compile-gate classifier (kriya/tools/
        # dependency_execution.py, Slice F) and compile_regression.compiler_error_locations. error_source_location_matches keeps every locator (excerpt anchoring).
        if error_text.startswith("[WARNING]", error_text.rfind("\n", 0, offset) + 1):
            continue
        key = (basename, line)
        if key not in seen:
            seen.add(key)
            locations.append(key)
    return locations


def error_source_location_matches(error_text: str) -> List[Tuple[str, int, int]]:
    """Every locator in the text, in order, as (basename, line, character offset of the match). The same shapes as
    extract_error_source_locations (which is this list without the offsets and without repeats); the offset lets a
    caller find WHERE in a long validator output a known location is reported (OPEN-FINDING-EVIDENCE-001)."""
    matches: List[Tuple[str, int, int]] = []
    for m in _ERROR_LOCATION_PATTERN.finditer(error_text):
        filepath = (m.group("jc_file") or m.group("jt_file") or m.group("py_file") or m.group("pc_file")
                    or m.group("ps_file") or m.group("cs_file"))
        line = (m.group("jc_line") or m.group("jt_line") or m.group("py_line") or m.group("pc_line")
                or m.group("ps_line") or m.group("cs_line"))
        matches.append((os.path.basename(filepath), int(line), m.start()))
    return matches


# D5 (KNOW A on demo-runtime-3, 2026-10-01): a runtime exception that names the
# candidate resource it failed on ("... defined in class path resource
# [ignite-config.xml]: Invalid property 'gridStartTime'") was grounded to the
# only candidate stack frame, the Java line that merely LOADS that resource,
# so recovery reopened a file with nothing wrong in it. Only formats measured
# on real runs (Spring 5.3 under `mvn -e exec:java`, evidence/demo-defect-d5)
# are recognized: Spring's Resource descriptions `class path resource [p]` and
# `file [p]`, and a `classpath:p` location. Deliberately not a general parser.
_RESOURCE_REFERENCE_PATTERN = re.compile(
    r"\bclass path resource \[(?P<classpath>[^\]\s]+)\]"
    r"|\bfile \[(?P<file>[^\]]+)\]"
    r"|\bclasspath\*?:(?P<location>[\w./-]+)"
    # RUNTIME-MISSING-CLASS-OWNER-001 (live 20261212T111718-28348215): Spring's UrlResource description `URL [file:/...]` and Ignite's
    # `springUrl=file:/...` name the loaded file by its URL; a file under the build's class output is the classpath resource it was copied from.
    r"|\bURL \[file:(?P<url>[^\]\s]+)\]"
    r"|\bspringUrl=file:(?P<springurl>[^\]\s,]+)"
)
# Build output a resource is copied into (Maven, Gradle): the remainder is the classpath-relative resource.
_CLASS_OUTPUT_DIRS = ("/target/classes/", "/target/test-classes/", "/build/resources/main/", "/build/resources/test/")
_CAUSED_BY = re.compile(r"^\s*Caused by: ", re.MULTILINE)
# Maven/Gradle resource roots: a classpath reference is relative to one of them.
_RESOURCE_ROOTS = ("src/main/resources/", "src/test/resources/")


@dataclass(frozen=True)
class FailureResourceReference:
    """One explicit resource reference in runtime failure output. `segment` is
    its exception's depth in the chain (0 = outermost, each `Caused by:` + 1)."""

    raw_reference: str
    normalized_reference: str
    kind: str  # "classpath" (classpath-root relative) | "file" (filesystem path)
    segment: int
    source: str = "runtime_exception"
    confidence: str = "DIRECT"


@dataclass(frozen=True)
class ResourceGrounding:
    """Resolution of a failure's resource references against the candidate files.
    `files` is the repair target (empty when nothing resolves or a reference is
    ambiguous); `loader_files` are the candidate stack frames kept as secondary
    evidence, never as repair targets."""

    files: Tuple[str, ...]
    references: Tuple[FailureResourceReference, ...]
    ambiguous: Tuple[Tuple[str, Tuple[str, ...]], ...]
    loader_files: Tuple[str, ...]


def _exception_segments(error_text: str) -> List[str]:
    """The text of each exception in the chain, outermost first."""
    return _CAUSED_BY.split(error_text)


def extract_runtime_resource_references(error_text: str) -> List[FailureResourceReference]:
    """Every explicit resource reference in runtime output, in order, with the
    depth of the exception that names it."""
    references = []
    for depth, segment in enumerate(_exception_segments(error_text)):
        for match in _RESOURCE_REFERENCE_PATTERN.finditer(segment):
            url = match.group("url") or match.group("springurl")
            if url:
                output_dir = next((d for d in _CLASS_OUTPUT_DIRS if d in url), None)
                raw, kind = url, "file"
                normalized = url.split(output_dir, 1)[1] if output_dir else url
                if output_dir:
                    kind = "classpath"
                references.append(FailureResourceReference(raw, normalized, kind, depth))
                continue
            raw = match.group("classpath") or match.group("location") or match.group("file")
            kind = "file" if match.group("file") else "classpath"
            normalized = raw.lstrip("/") if kind == "classpath" else raw
            references.append(FailureResourceReference(raw, normalized, kind, depth))
    return references


def resolve_resource_reference(
    reference: FailureResourceReference, known_files: Iterable[str], workspace_root: Optional[str],
) -> Tuple[str, Tuple[str, ...]]:
    """("resolved", (file,)) | ("ambiguous", files) | ("unresolved", ()).
    Order: exact workspace-relative path, exact resource-root-relative path, then
    a unique basename for a bare file name; no fuzzy or substring matching.
    Every tier is an exact match against the workspace-relative candidate files,
    so a path outside the workspace (which becomes `../...` here) never resolves.
    An absolute path is read only relative to `workspace_root`."""
    known = list(dict.fromkeys(known_files))
    ref = reference.normalized_reference
    if os.path.isabs(ref):
        if not workspace_root:
            return "unresolved", ()
        ref = os.path.relpath(os.path.realpath(ref), os.path.realpath(workspace_root))
    ref = os.path.normpath(ref).replace(os.sep, "/")
    tiers = [[f for f in known if f == ref]]
    if reference.kind == "classpath":
        tiers.append([f for f in known if any(f == root + ref or f.endswith("/" + root + ref)
                                              for root in _RESOURCE_ROOTS)])
    if "/" not in ref:
        tiers.append([f for f in known if os.path.basename(f) == ref])
    for matches in tiers:
        if len(matches) == 1:
            return "resolved", (matches[0],)
        if matches:
            return "ambiguous", tuple(matches)
    return "unresolved", ()


def _candidate_frame_files(segment: str, known_files: Iterable[str]) -> set:
    names = {name for name, _line in extract_error_source_locations(segment)}
    return {f for f in known_files if os.path.basename(f) in names}


def ground_runtime_resource_failure(
    error_text: str, known_files: Iterable[str], workspace_root: Optional[str] = None,
) -> Optional[ResourceGrounding]:
    """A candidate resource named by the runtime exception is the repair target,
    ahead of a candidate stack frame that only loads it - unless the innermost
    exception has a candidate frame of its own (the candidate code itself threw,
    e.g. a bean constructor), in which case the stack evidence stands and this
    returns None. The deepest exception that names a resolvable candidate
    resource decides; an ambiguous reference there grounds nothing."""
    known = list(dict.fromkeys(known_files))
    references = extract_runtime_resource_references(error_text)
    if not references:
        return None
    segments = _exception_segments(error_text)
    innermost = _candidate_frame_files(segments[-1], known)
    enclosing = _candidate_frame_files(segments[-2], known) if len(segments) > 1 else set()
    if innermost - enclosing:
        return None
    resolutions = [(ref, *resolve_resource_reference(ref, known, workspace_root)) for ref in references]
    deepest = max((ref.segment for ref, status, _ in resolutions if status != "unresolved"), default=None)
    if deepest is None:
        return None
    chosen = [(ref, status, files) for ref, status, files in resolutions if ref.segment == deepest
              and status != "unresolved"]
    ambiguous = tuple((ref.raw_reference, files) for ref, status, files in chosen if status == "ambiguous")
    resolved = () if ambiguous else tuple(dict.fromkeys(files[0] for _ref, _status, files in chosen))
    loaders = tuple(sorted(set().union(*(_candidate_frame_files(s, known) for s in segments)) - set(resolved)))
    return ResourceGrounding(resolved, tuple(ref for ref, _s, _f in chosen), ambiguous, loaders)


# ADAPTIVE-OWNER-RECOVERY-001 (owner GO 0.0.46, 2026-12-17; MEASURED on live 20261214T092035-3d3244e0 s8): the runtime exception quoted a
# configured VALUE, not a resource name ("class org.apache.ignite.IgniteCheckedException: Work directory path must be absolute:
# #system['user.dir']/ignite-work"); the only candidate frame was the Java line that loads the configuration, so the stack locator grounded
# the loader. The value is data of exactly one candidate configuration file. Supported formats, each read format-aware with what Kriya already
# depends on (comments never count): XML (ElementTree: attribute values and element text), Java .properties (key=value lines) and YAML
# (safe_load scalars). Anything else grounds nothing.
_CONFIGURATION_VALUE_SUFFIXES = (".xml", ".properties", ".yaml", ".yml")
# A value is matched only when it is not a bare word or number (those occur everywhere) and has some length.
_CONFIGURATION_VALUE_MIN_CHARS = 8
_BARE_TOKEN = re.compile(r"[A-Za-z0-9_]+")
# What may surround a quoted value in an exception message (the value itself is matched exactly; these only delimit it).
_VALUE_OPENERS = frozenset(" \t\"'[(<=:")
_VALUE_CLOSERS = frozenset(" \t\"'])>,;:")


@dataclass(frozen=True)
class ConfigurationValueGrounding:
    """The candidate configuration file whose own value the deepest exception that quotes one failed on. ``files`` is empty when the
    match is not unique (``ambiguous`` names every file holding a matched value) or when a non-configuration candidate also holds it."""

    files: Tuple[str, ...]
    values: Tuple[str, ...]
    ambiguous: Tuple[str, ...]
    loader_files: Tuple[str, ...]


def _configuration_values(path: str, text: str) -> List[str]:
    """The values a configuration file declares, read by its format (comments excluded); an unreadable or malformed file has none."""
    values: List[str] = []
    lower = path.lower()
    try:
        if lower.endswith(".xml"):
            for element in ElementTree.fromstring(text).iter():
                values.extend(element.attrib.values())
                if element.text and element.text.strip():
                    values.append(element.text.strip())
        elif lower.endswith(".properties"):
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or stripped[0] in "#!":
                    continue
                match = re.match(r"[^=:\s]+\s*[=:\s]\s*(.*)$", stripped)
                if match and match.group(1).strip():
                    values.append(match.group(1).strip())
        elif lower.endswith((".yaml", ".yml")):
            pending: List[Any] = list(yaml.safe_load_all(text))
            while pending:
                item = pending.pop()
                if isinstance(item, dict):
                    pending.extend(item.values())
                elif isinstance(item, list):
                    pending.extend(item)
                elif isinstance(item, str) and item.strip():
                    values.append(item.strip())
    except Exception:    # noqa: BLE001 - a malformed file declares no value we can match exactly; grounding stays closed
        return []
    return [value for value in values
            if len(value) >= _CONFIGURATION_VALUE_MIN_CHARS and not _BARE_TOKEN.fullmatch(value) and "\n" not in value]


def _exception_messages(segment: str) -> List[str]:
    """The exception header messages of one segment of the chain (each header line and the message lines under it, frames excluded)."""
    lines = segment.split("\n")
    messages: List[str] = []
    for index, line in enumerate(lines):
        if not _EXCEPTION_HEADER_LINE.match(line):
            continue
        block = [line]
        for following in lines[index + 1:index + 1 + _EXCEPTION_MESSAGE_LINES]:
            if _STACK_FRAME_LINE.match(following) or _EXCEPTION_HEADER_LINE.match(following):
                break
            block.append(following)
        messages.append("\n".join(block))
    return messages


def _quotes_value(message: str, value: str) -> bool:
    """``value`` occurs in ``message`` exactly and delimited (never as a fragment of a longer token)."""
    start = message.find(value)
    while start >= 0:
        end = start + len(value)
        before = message[start - 1] if start > 0 else " "
        after = message[end] if end < len(message) else " "
        if after == "." and (end + 1 >= len(message) or message[end + 1] in " \t\n"):
            after = " "          # a sentence's full stop after the value
        if after == "\n":
            after = " "
        if before in _VALUE_OPENERS and after in _VALUE_CLOSERS:
            return True
        start = message.find(value, start + 1)
    return False


def ground_runtime_configuration_value(
    error_text: str, known_files: Iterable[str], workspace_root: Optional[str],
) -> Optional[ConfigurationValueGrounding]:
    """The candidate configuration file a runtime exception failed on, when the exception quotes one of that file's own declared values.

    Under the same frame precedence as ``ground_runtime_resource_failure``: the deepest exception whose message quotes a configuration
    value decides, and when that exception has a candidate frame of its own (the candidate code threw it) the stack evidence stands and
    this returns None. The value must be declared by exactly one candidate configuration file (read by its format, comments excluded) and
    occur in no other candidate file at all (a Java constant holding the same text is a competing source): otherwise nothing is grounded.
    Only the current bytes are read; no file name is ever guessed from the message wording."""
    if not workspace_root:
        return None
    known = list(dict.fromkeys(known_files))
    contents: Dict[str, str] = {}
    for path in known:
        try:
            with open(os.path.join(workspace_root, path), "r", encoding="utf-8", errors="replace") as fh:
                contents[path] = fh.read()
        except OSError:
            continue
    declared = {path: _configuration_values(path, text) for path, text in contents.items()
                if path.lower().endswith(_CONFIGURATION_VALUE_SUFFIXES) and classify_file_role(path) is FileRole.CONFIG}
    if not any(declared.values()):
        return None
    segments = _exception_segments(error_text)
    for depth in range(len(segments) - 1, -1, -1):
        messages = _exception_messages(segments[depth])
        quoted = sorted({value for values in declared.values() for value in values
                         if any(_quotes_value(message, value) for message in messages)})
        if not quoted:
            continue
        own_frames = _candidate_frame_files(segments[depth], known)
        enclosing = _candidate_frame_files(segments[depth - 1], known) if depth > 0 else set()
        if own_frames - enclosing:
            return None
        loaders = tuple(sorted(set().union(*(_candidate_frame_files(s, known) for s in segments))))
        holders = sorted(path for path, values in declared.items() if set(values) & set(quoted))
        competing = sorted(path for path, text in contents.items()
                           if path not in declared and any(value in text for value in quoted))
        if len(holders) != 1 or competing:
            return ConfigurationValueGrounding((), tuple(quoted), tuple(holders + competing), loaders)
        return ConfigurationValueGrounding((holders[0],), tuple(quoted), (), tuple(f for f in loaders if f != holders[0]))
    return None


# D5b: a stack frame line, and an exception header line (the message a frame
# belongs to): `x.y.SomeException: msg`, `Caused by: ...`, the JVM's
# `Exception in thread "main" ...`, and Ignite's `class x.y.SomeException: msg`.
_STACK_FRAME_LINE = re.compile(r"^\s+(?:at\s|\.\.\.\s\d+\s)")
_EXCEPTION_HEADER_LINE = re.compile(
    r"^\s*(?:Caused by:\s+|Exception in thread \"[^\"]*\"\s+|class\s+)?"
    r"(?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*(?:Exception|Error|Throwable)(?::|\s*$)"
)
# Lines a multi-line exception message may span above its first frame.
_EXCEPTION_MESSAGE_LINES = 5


def _exception_block_start(raw_output: str, line_start: int) -> Optional[int]:
    """For a stack frame starting at ``line_start``: the start of the header
    line of the exception block that frame belongs to (the nearest header
    above the block's frames), or None when there is none to find."""
    lines = raw_output[:line_start].split("\n")[:-1]  # the lines above the frame
    index = len(lines)
    while index > 0 and _STACK_FRAME_LINE.match(lines[index - 1]):
        index -= 1
    for candidate in range(index - 1, max(-1, index - 1 - _EXCEPTION_MESSAGE_LINES), -1):
        if _EXCEPTION_HEADER_LINE.match(lines[candidate]):
            return sum(len(line) + 1 for line in lines[:candidate])
    return None


def grounded_evidence_excerpt(raw_output: str, grounded_files: Iterable[str], limit: int = 2000) -> str:
    """The bounded failure evidence a reopened owner is shown. The first `limit`
    characters, as before - unless they name none of the grounded files and the
    output does later: then the window starts at the line of that first mention
    (D5: live runtime output carried ~3.4 KB of Maven offline warnings before the
    exception, so the owner saw no error at all). When that line is a stack
    frame, the window starts at the header of the exception block the frame
    belongs to (D5b: the message explaining the frame sits above it; a
    `Caused by:` block is its own exception); no header within reach keeps the
    frame line."""
    if len(raw_output) <= limit:
        return raw_output
    names = [os.path.basename(f) for f in grounded_files if f]
    pattern = re.compile("|".join(rf"(?<![\w.-]){re.escape(n)}(?![\w-])" for n in names)) if names else None
    start = 0
    match = pattern.search(raw_output) if pattern is not None and not pattern.search(raw_output, 0, limit) else None
    if match is not None:
        start = raw_output.rfind("\n", 0, match.start()) + 1
        line_end = raw_output.find("\n", start)
        if _STACK_FRAME_LINE.match(raw_output[start:line_end if line_end >= 0 else len(raw_output)]):
            header = _exception_block_start(raw_output, start)
            if header is not None:
                start = header
    return _with_root_causes(raw_output, start, limit)


# RUNTIME-MISSING-CLASS-OWNER-001 (live 20261212T111718-28348215): the window from the first mention of the file was 2000 characters of stack
# frames that ended before the decisive `Caused by: ... Cannot find class [...]`, so the reopened owner would have repaired blind.
_ROOT_CAUSE_BUDGET = 900


def _with_root_causes(raw_output: str, start: int, limit: int) -> str:
    """``raw_output[start:start + limit]``, unless exception headers (the message lines of the chain, innermost last) lie AFTER that window:
    then the window is shortened and the deepest of those headers are appended, frames omitted, so the excerpt stays within ``limit`` and
    always carries the root cause."""
    window = raw_output[start:start + limit]
    end = start + len(window)
    outside = []
    offset = 0
    for line in raw_output.splitlines(keepends=True):
        line_start, offset = offset, offset + len(line)
        if line_start >= end and _EXCEPTION_HEADER_LINE.match(line):  # deeper in the chain; an earlier exception is unrelated (D5b)
            text = line.strip()
            if text not in outside:
                outside.append(text)
    if not outside:
        return window
    chain = ""
    for text in reversed(outside):  # innermost (the root cause) first into the budget
        candidate = text[:400] + ("\n" + chain if chain else "")
        if len(candidate) > _ROOT_CAUSE_BUDGET:
            break
        chain = candidate
    if not chain:
        chain = outside[-1][:_ROOT_CAUSE_BUDGET]
    tail = "\n[...]\nException chain beyond this excerpt (stack frames omitted):\n" + chain
    return window[:max(0, limit - len(tail))] + tail


def _files_by_basename(known_files: Iterable[str]) -> Dict[str, List[str]]:
    """Groups known files by basename, preserving EVERY file sharing a
    basename - not just the last one seen. A plain `{os.path.basename(f): f
    for f in known_files}` dict comprehension (the shape both call sites
    below independently used, before this fix) silently drops all but the
    LAST file for a shared basename (e.g. the same-named class in two
    packages, or a `test/`+`main/` tree with a same-named fixture) - a
    FileLocation or a source-context snippet could silently attach to the
    WRONG file's path whenever two known files share a basename. Found by
    code inspection, 2026-08-14 (the file-attribution-consolidation
    taxonomy review), zero live incident yet but zero test coverage either.
    extract_implicated_files() was never affected (it already scans via a
    list comprehension over every known file, not a basename dict), which is
    exactly why this went unnoticed elsewhere - this is the one shared
    helper both basename-keyed call sites now use instead of each
    reimplementing the same lossy dict."""
    by_basename: Dict[str, List[str]] = {}
    for f in known_files:
        by_basename.setdefault(os.path.basename(f), []).append(f)
    return by_basename


def _build_error_source_context(
    worktree_path: str, error_text: str, known_files: Iterable[str]
) -> Dict[str, str]:
    """For each (file, line) the error text locates, reads a small window of
    the REAL current source around that line from the worktree and formats it
    for direct inclusion in that file's own retry prompt - the exact broken
    line(s), not a prose description buried inside a noisy multi-line Maven
    build banner. Generic across any compile error shape (see
    extract_error_source_locations). Returns {filepath: formatted_snippet},
    keyed by the real relative filepath (matched against known_files by
    basename, since the error text's own path may be absolute/worktree-
    rooted) - a location naming a file Kriya doesn't know about (already
    deleted, or a dependency's own source) is silently skipped, not an error.
    A basename shared by more than one known file (see _files_by_basename)
    adds context for EVERY matching file, not just one - the error text
    itself gives no way to disambiguate which of several same-named files it
    meant, so showing all of them is the honest behavior."""
    locations = extract_error_source_locations(error_text)
    if not locations:
        return {}
    by_basename = _files_by_basename(known_files)
    return build_source_context_for_locations(
        worktree_path,
        [(filepath, line_no) for filename, line_no in locations for filepath in by_basename.get(filename, [])],
    )


def build_source_context_for_locations(worktree_path: str, locations: Iterable[Tuple[str, int]]) -> Dict[str, str]:
    """The source window for each already-resolved (relative filepath, line), read fresh from the worktree. Shared by
    _build_error_source_context (locations found in the error text) and by a carried open finding, whose validator-owned
    locations are known although the latest failure's own text names none (OPEN-FINDING-EVIDENCE-001)."""
    context_by_file: Dict[str, str] = {}
    for filepath, line_no in locations:
        try:
            with open(os.path.join(worktree_path, filepath), "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except Exception as ex:
            logger.debug(f"Failed to read source context for {filepath}:{line_no}: {ex}")
            continue
        if not (1 <= line_no <= len(lines)):
            continue
        start, end = max(0, line_no - 4), min(len(lines), line_no + 3)
        snippet = "\n".join(
            f"{'>>' if (i + 1) == line_no else '  '} {i + 1}: {lines[i].rstrip()}"
            for i in range(start, end)
        )
        context_by_file[filepath] = (
            context_by_file.get(filepath, "")
            + f"\n=== Source context at the reported error location (line {line_no}) ===\n{snippet}\n"
        )
    return context_by_file


def _resolve_file_locations(error_text: str, known_files: Iterable[str]) -> List[FileLocation]:
    """Same basename resolution _build_error_source_context() does internally
    (via _files_by_basename, shared rather than reimplemented), but returning
    structured FileLocation objects for a Failure instead of a prompt-ready
    snippet dict - lets a compile-error raise site populate
    Failure.file_locations directly instead of leaving it to be re-derived
    later from str(e). A basename shared by more than one known file produces
    a FileLocation for EACH matching file, same reasoning as
    _build_error_source_context above."""
    by_basename = _files_by_basename(known_files)
    locations: List[FileLocation] = []
    for filename, line_no in extract_error_source_locations(error_text):
        for filepath in by_basename.get(filename, []):
            locations.append(FileLocation(filepath=filepath, line=line_no))
    return locations


def _capture_failed_content(worktree_path: str, files: Iterable[str]) -> Dict[str, str]:
    """Reads the real current content of every given file from the worktree at
    the moment a Failure is raised - still on disk, since the next Developer
    attempt hasn't overwritten it yet. Closes a real forensics gap found live
    (2026-08-04 eval harness batch): a failed attempt's actual generated
    content was otherwise never persisted anywhere, only the tool's error
    text, making a recurring live bug impossible to root-cause after the
    fact. Best-effort - a file that can't be read (already deleted, race)
    is silently skipped, matching _build_error_source_context's own
    tolerance for a location naming a file Kriya doesn't have."""
    content: Dict[str, str] = {}
    for filepath in files:
        try:
            with open(os.path.join(worktree_path, filepath), "r", encoding="utf-8", errors="replace") as fh:
                content[filepath] = fh.read()
        except Exception as ex:
            logger.debug(f"Failed to capture failed content for {filepath}: {ex}")
    return content


def find_cross_package_symbol_mismatch(
    compile_output: str,
    type_index: Dict[str, List[str]],
    java_packages: Dict[str, Optional[str]],
) -> Optional[Tuple[str, str, str]]:
    """Detects a Java compile failure caused by a cross-milestone PACKAGE
    mismatch, not a genuinely missing/typo'd class - found live, 2026-08-22
    (ignite_qpid_protocol milestone 3/4): a fresh milestone's Architect chose
    a Maven-conventional package (`com.example`) for its own new file, but an
    EARLIER milestone's already-established file lives in the default
    package (no package declaration at all) - a `cannot find symbol: class
    Protocol, location: class com.example.App` error that recurred BYTE-FOR-
    BYTE IDENTICAL across 3+ retries, because a class in one named package
    can never reference a class in a different (or the default) package,
    under any circumstances - not a missing import, a genuine language-level
    incompatibility no amount of prose-level retrying can resolve. The
    Developer's own reasoning actually diagnosed this correctly, more than
    once, then talked itself out of fixing it every time - caught between
    "only touch the targeted file" and "don't restructure what already
    works". This function exists to hand the retry loop a diagnosis precise
    enough that there's nothing left to talk itself out of.

    type_index is the SAME Dict[str, List[str]] (".java:SimpleName" ->
    [paths], extension-scoped) _build_workspace_type_index() already builds
    for the duplicate-type-across-files gate - full reuse, no new indexing.
    java_packages is {filepath: package_or_None} for every currently-tracked
    .java file (the caller's own responsibility - see
    _build_java_package_map() in attempt.py - keeping this function pure and
    trivially testable, matching ground_java_entrypoint_in_no_build_file_
    projects()'s own established separation of I/O from decision logic).

    Returns (missing_symbol, referencing_path, candidate_path) - the file
    that's MISSING the symbol (referencing_path) and the file that ALREADY
    HAS it under a different package (candidate_path) - or None whenever
    this can't be resolved with confidence: the symbol isn't in type_index
    at all (a genuinely missing/typo'd class - let the existing generic
    compile-failure path handle it), the symbol resolves to more than one
    file (an ambiguity a flat lookup can't safely break), the candidate's
    package already matches the referencing class's own package (not
    actually a mismatch - some other compile error), or the referencing
    file's own path can't be uniquely resolved the same way."""
    for missing_symbol, referencing_qualified in dict.fromkeys(
        _ERROR_USE_SITE_MISSING_SYMBOL_PATTERN.findall(compile_output)
    ):
        candidates = type_index.get(f".java:{missing_symbol}", [])
        if len(candidates) != 1:
            continue
        candidate_path = candidates[0]
        # Membership check, not .get()'s silent default: a candidate whose
        # package was never actually read (out of the caller's known-files
        # scope) must never be treated as "confirmed no package" - that
        # would collide with a genuine default-package file and could
        # fabricate a mismatch (or miss a real one) from pure absence of
        # data, not evidence.
        if candidate_path not in java_packages:
            continue
        candidate_pkg = java_packages[candidate_path]
        referencing_pkg = (
            referencing_qualified.rsplit(".", 1)[0] if "." in referencing_qualified else None
        )
        if candidate_pkg == referencing_pkg:
            continue
        referencing_simple = referencing_qualified.rsplit(".", 1)[-1]
        referencing_matches = [
            p for p in type_index.get(f".java:{referencing_simple}", [])
            if p != candidate_path and java_packages.get(p, object()) == referencing_pkg
        ]
        if len(referencing_matches) != 1:
            continue
        return missing_symbol, referencing_matches[0], candidate_path
    return None


def build_cross_package_mismatch_message(
    missing_symbol: str,
    referencing_path: str,
    referencing_pkg: Optional[str],
    candidate_path: str,
    candidate_pkg: Optional[str],
) -> str:
    """The part that actually breaks the retry deadlock, not just detects it -
    see find_cross_package_symbol_mismatch()'s own docstring for the live
    incident where the Developer correctly diagnosed a package mismatch
    THREE TIMES and never fixed it, stuck between "only touch the targeted
    file" and "don't restructure what already works". States plainly that
    changing the referencing (new, current-milestone) file's package is a
    REQUIRED compatibility fix, not a forbidden restructuring - and defaults
    to recommending exactly that direction (adapt the new file to the
    established one, never the reverse) so this stays consistent with, not
    in tension with, the "don't touch already-established, working files"
    instruction milestone goals already carry."""
    referencing_desc = f"package `{referencing_pkg}`" if referencing_pkg else "the default (unnamed) package"
    candidate_desc = f"package `{candidate_pkg}`" if candidate_pkg else "the default (unnamed) package"
    return (
        f"PACKAGE MISMATCH: {referencing_path} (in {referencing_desc}) references `{missing_symbol}`, "
        f"which already exists at {candidate_path} - but that file is declared in {candidate_desc}, "
        "a DIFFERENT package. This is a Java language rule, not a missing import: a class in one "
        "named package can NEVER reference a class in a different (or the default) package under "
        "any circumstances, no matter how the import statement is written. "
        f"REQUIRED FIX: change {referencing_path} to use {candidate_desc} (matching "
        f"{candidate_path}, which already works and should NOT be moved or modified). "
        "This is a REQUIRED compatibility fix, not a forbidden restructuring of already-working "
        f"code - {candidate_path} stays exactly as it is; only {referencing_path}'s own package "
        "changes, since it is the new file being added to an existing, already-established "
        "package layout."
    )


def _build_quality_gate_failure(
    type_: str,
    message: str,
    raw_output: str,
    worktree_path: str,
    known_files: Iterable[str],
    attempt: int,
    extra_likely_files: Optional[List[str]] = None,
) -> Failure:
    """Shared construction for the compile/test/run_verification/regression_test
    raise sites - each just supplies its own type/message/raw_output (and, for
    run_verification, RunVerifierAgent.grade()'s already-validated likely_files
    as extra_likely_files). Populates file_locations/likely_files/failed_content
    uniformly instead of leaving them to be re-derived later from str(e), and
    captures failed_content only for the files this failure actually implicates
    (not every written file) to keep the I/O bounded."""
    known_files = list(known_files)
    file_locations = _resolve_file_locations(raw_output, known_files)
    likely_files = list(dict.fromkeys(
        (extra_likely_files or []) + extract_implicated_files(raw_output, known_files)
    ))
    implicated = sorted({loc.filepath for loc in file_locations} | set(likely_files))
    return Failure(
        type=type_,
        message=message,
        raw_output=raw_output,
        file_locations=file_locations,
        likely_files=likely_files,
        failed_content=_capture_failed_content(worktree_path, implicated),
        attempt=attempt,
    )


def _paths_printed_in(text: str, known_files: Iterable[str]) -> List[str]:
    """The known repository paths ``text`` prints, as whole paths: 'pom.xml' is not found inside 'module/pom.xml', and a
    bare word is not a path. Deterministic - no basename or substring guessing."""
    return [
        path for path in dict.fromkeys(known_files)
        if re.search(r"(?<![\w./-])" + re.escape(path) + r"(?![\w-])", text)
    ]


def build_static_rule_failure(
    static_violation: str, worktree_path: str, known_files: Iterable[str], attempt: int,
    writable_paths: Optional[Collection[str]] = None,
) -> Failure:
    """The failure for a deterministic static-rule violation.

    D2: every static check prints the repository path(s) its finding is about, so those paths are the validator's own
    subject - deterministic evidence, not a guess. They are recorded as ``authoritative_files``, which attribute_failure()
    ranks above the model's self-diagnosis (a claim about the model's own output); model narrative cannot move the subject
    of a finding the validator located. A violation that prints no known path gets no authority (the pre-existing
    attribution ladder applies unchanged).

    ``writable_paths`` (the unit's ALLOWLIST write scope, when it has one): a finding spanning an in-scope file and an out-of-scope
    one keeps only the in-scope subject as authority, so mixed evidence does not turn an ordinary retry into a plan-scope abort
    (review of D2); if none of the printed paths is writable all are kept and the existing scope handling applies."""
    known_files = list(known_files)
    failure = _build_quality_gate_failure(
        type_="static_rule_violation",
        message=f"STATIC RULE VIOLATION: {static_violation}",
        raw_output=static_violation,
        worktree_path=worktree_path,
        known_files=known_files,
        attempt=attempt,
    )
    printed = _paths_printed_in(static_violation, known_files)
    writable = [path for path in printed if path in set(writable_paths or ())]
    failure.authoritative_files = writable or printed
    return failure


# Known build-tool signatures for "the test PROCESS itself was killed",
# distinct from an ordinary assertion/compile failure - PRV-06 (2026-08-28,
# real live-validation finding): a JUnit test invoked a System.exit()-calling
# main() in-process, which kills the Surefire fork outright rather than
# reporting a normal test result. Deliberately a signature LIST (not a single
# string) so a future stack's equivalent (pytest's own worker-crash text,
# Node's forced-exit output, ...) can be added without restructuring the
# caller - only the Java/Surefire entries are populated now, matching the
# one stack this incident's live evidence actually covers; do not add
# unverified signatures for other stacks speculatively.
_PROCESS_TERMINATION_SIGNATURES: Tuple[str, ...] = (
    "SurefireBooterForkException",
    "forked VM terminated",
    "VM crash or System.exit called?",
)

_PROCESS_TERMINATION_GUIDANCE = (
    "This is a process-boundary/testability conflict, not an ordinary assertion "
    "failure: the test runner's own process was killed while running a test. Resolve "
    "it structurally or verify the terminating behavior out-of-process instead of "
    "invoking it directly from a test. A single-file edit that toggles the terminating "
    "call cannot resolve this structural conflict."
)

_VERIFICATION_STRATEGY_INCOMPATIBLE_GUIDANCE = (
    "VERIFICATION_STRATEGY_INCOMPATIBLE: the test runner's own process was killed "
    "because the test invoked process-terminating application behavior IN-PROCESS. "
    "Do not change or remove the product's required process-exit behavior. Repair "
    "only the verification strategy: observe that CLI path through a child process "
    "and assert its exit code/stdout/stderr, or leave process-exit verification to "
    "the declared application_runtime verifier. Do not use SecurityManager exit "
    "interception and do not add dependencies or annotations to support it."
)

_CRASHED_TEST_CLASS_RE = re.compile(r"Crashed tests:\s*\n(?:\[ERROR\]\s*)?([\w.$]+)")


def _crashed_test_artifacts(raw_output: str, known_files: Iterable[str]) -> List[str]:
    match = _CRASHED_TEST_CLASS_RE.search(raw_output or "")
    if not match:
        return []
    simple_name = match.group(1).rsplit(".", 1)[-1].split("$", 1)[0]
    return sorted(
        path for path in known_files
        if classify_file_role(path) is FileRole.TEST
        and os.path.splitext(os.path.basename(path))[0] == simple_name
    )


def detect_process_termination_signature(output: str) -> Optional[str]:
    """Returns the first known process/fork-termination signature found in
    `output`, or None. Pure/deterministic - no LLM call, matching this
    module's own "ground before it reaches the model" role."""
    text = output or ""
    for signature in _PROCESS_TERMINATION_SIGNATURES:
        if signature in text:
            return signature
    return None


def _build_test_quality_gate_failure(
    type_: str,
    banner: str,
    raw_output: str,
    worktree_path: str,
    known_files: Iterable[str],
    attempt: int,
) -> Failure:
    """Same contract as _build_quality_gate_failure, for the "test"/
    "targeted_test" call sites specifically - upgrades `type_`/`banner` to
    the process-termination shape when `raw_output` carries a known
    signature (see _PROCESS_TERMINATION_SIGNATURES above), so the retry
    loop's own failure-family signature (keyed off `type_`) treats this as
    genuinely distinct from an ordinary test failure, and the Developer
    sees the structural guidance instead of re-deriving it (inconsistently)
    from scratch every attempt. `raw_output` itself is left untouched -
    still just the tool's real output, used for file-location extraction -
    only `banner` (the human/model-facing message) gets the guidance
    prepended."""
    signature = detect_process_termination_signature(raw_output)
    if signature:
        crashed_tests = _crashed_test_artifacts(raw_output, known_files)
        type_ = (
            "verification_strategy_incompatible"
            if crashed_tests else "test_process_terminated"
        )
        label = (
            "VERIFICATION_STRATEGY_INCOMPATIBLE"
            if crashed_tests else "TEST_PROCESS_TERMINATED"
        )
        guidance = (
            _VERIFICATION_STRATEGY_INCOMPATIBLE_GUIDANCE
            if crashed_tests else _PROCESS_TERMINATION_GUIDANCE
        )
        banner = (
            f"{label} (evidence: {signature!r}):\n"
            f"{guidance}\n\n{raw_output}"
        )
    failure = _build_quality_gate_failure(
        type_, banner, raw_output, worktree_path, known_files, attempt,
    )
    if signature and crashed_tests:
        failure.likely_files = crashed_tests
        failure.diagnostics = {
            **(failure.diagnostics or {}),
            "reason_code": "VERIFICATION_STRATEGY_INCOMPATIBLE",
            "crashed_test_artifacts": crashed_tests,
        }
    return failure


def _strip_build_tool_info_noise(text: str) -> str:
    """Strips lines that start with Maven's own `[INFO]`-level log prefix before the
    plain-substring implication scan below runs. Maven prints an unconditional
    reactor/build banner ("[INFO]   from pom.xml", "[INFO] Building <name> ...") on
    EVERY invocation, success or failure - a known file's name appearing only inside
    that banner is not evidence it caused anything, any more than the 2026-08-10 fix's
    original finding was (see that fix's docstring note above) - it's just the build
    tool announcing itself.

    Found live again, 2026-08-12 (ignite_qpid_protocol): the 2026-08-10 fix above only
    helps when a REAL locator exists for some OTHER file to outrank the banner mention.
    A Runtime Verification hang (an unclosed resource keeping the JVM alive after all
    application logic already succeeded) produces NO compile-style locator anywhere -
    there's no error to point at, the code that's actually wrong is a `finally` block
    that never called `.close()` - so `located_basenames` is always empty for this
    failure class, the "prefer a locator" branch above never engages, and the plain
    substring fallback matched "pom.xml" via this exact banner line on every targeted
    retry of a real run, even though the Developer's own fix-analysis correctly
    diagnosed the true broken file (the main entrypoint) each time - the targeting
    mechanism simply never gave it that file to edit, burning the whole retry budget
    on a file that could never contain the fix.

    Deliberately narrow: only strips lines literally prefixed `[INFO]`, Maven's own
    log-level marker for its own banner/preamble noise. A genuine pom.xml problem is
    reported via `[ERROR]`/`[FATAL]` lines (e.g. "[FATAL] 'modelVersion' is missing.
    @ line 1, column 10", or a bare non-prefixed message like "Non-resolvable parent
    POM: ... in pom.xml") - neither is touched by this, so real pom.xml-caused
    failures remain fully detectable exactly as before."""
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("[INFO]")
    )


def extract_implicated_files(error_text: str, known_files: Iterable[str]) -> List[str]:
    """Deterministically identifies which of this run's already-written files a
    Quality Gate failure implicates, for the Developer retry loop's targeted-retry
    path - no LLM call. A known file counts as implicated if its basename (or full
    relative path) literally appears in the error/output text, which naturally
    covers every failure type without per-tool-specific parsing: compiler errors
    name the file directly (`path/File.java:[19,45] ...`), test runners name the
    failing test file, and even some runtime stack traces mention a class/file
    name. A failure that names no known file (a bare exit code, a Maven plugin
    config error with no source file involved, etc.) simply yields no matches -
    that attempt falls back to a full-file-set retry instead, exactly as if this
    function didn't exist. Best-effort/heuristic by design: a false-positive match
    is low-cost since targeted retries are soft-scoped (the model may still touch
    other files if a fix genuinely needs it), not a hard restriction.

    Prefers a precise file:line locator (extract_error_source_locations - javac's
    `File.java:[line,col]`, or a JVM stack trace's `(File.java:line)`) over a bare
    substring match when at least one known file has one. Found live, 2026-08-10
    (ignite_qpid_protocol): Maven's OWN reactor startup banner
    ("[INFO]   from pom.xml") appears verbatim in the captured output of every
    single Maven build, success or failure, regardless of what actually broke -
    so the old plain-substring check unconditionally implicated pom.xml on
    effectively every retry for any Maven Java goal. Confirmed live: a targeted
    retry burned a full extra per-file completion call on "Developer fix analysis
    for 'pom.xml'" correctly diagnosing an unrelated `BufferOverflowException` in
    ProtocolParser.java, then regenerating pom.xml with nothing useful to change -
    real wall-clock cost (one extra multi-minute completion per retry attempt) for
    a file a build-manifest edit could never plausibly have fixed. A file named
    alongside a real, precise line locator is much stronger evidence of genuine
    involvement than a filename appearing anywhere in a noisy multi-line build-tool
    banner - deliberately reuses the SAME general locator mechanism
    _resolve_file_locations()/_build_error_source_context() already rely on,
    rather than special-casing pom.xml/Maven by name. When no known file has a
    locator at all (a bare exit code, a non-Java stack, a dependency-resolution
    error with no file:line info), falls back to a plain substring scan - with
    Maven's own `[INFO]`-level banner noise stripped first (see
    _strip_build_tool_info_noise), so a build tool announcing its own manifest
    file's name can't masquerade as evidence when nothing else narrows the
    result either (found live, 2026-08-12 - see that helper's own docstring).
    This still only narrows the result when real evidence is available, never
    adds a new failure-to-match case; a genuine pom.xml-caused failure (which
    Maven reports via `[ERROR]`/`[FATAL]` lines, or a bare non-prefixed message)
    remains fully detectable exactly as before."""
    known_files = list(known_files)
    located_basenames = {basename for basename, _line in extract_error_source_locations(error_text)}
    if located_basenames:
        located = [f for f in known_files if os.path.basename(f) in located_basenames]
        if located:
            return located
        # A precise file:line locator exists but names NO known file at all -
        # found live, 2026-08-22 (ignite_qpid_protocol, workspace reused
        # across two unrelated runs without clearing prior output): a fresh
        # milestone 1 wrote only Protocol.java/Main.java, but the compile
        # error's real locators pointed at App.java/ProtocolTest.java - stale
        # leftovers from an EARLIER run's different package layout, sitting
        # in the workspace root, swept into this attempt's Maven compile scope
        # by the worktree sync, but never part of state.all_files_written or
        # ctx.established_files. Falling through to the substring/stem scan
        # below in this situation is actively dangerous: the error text
        # necessarily repeats the missing symbol's bare name ("cannot find
        # symbol: class Protocol") many times, which the bare-TitleCase-stem
        # fallback then misreads as evidence implicating Protocol.java - a
        # known, unrelated file that already correctly defines that class -
        # burning the whole retry budget re-editing it while the real,
        # unrecognized files causing the error are never even considered.
        # Stronger, more specific evidence (a real locator) must never be
        # overridden by a weaker heuristic just because it names files
        # outside this run's own scope - return the honest "nothing known
        # implicated" answer instead, so the caller falls back to a full-set
        # retry rather than confidently targeting the wrong file.
        return []

    scan_text = _strip_build_tool_info_noise(error_text)
    implicated = []
    for filepath in known_files:
        basename = os.path.basename(filepath)
        # Filename-token boundaries matter: ``App.java`` is not evidence for
        # that file when the validator actually named ``IntegrationApp.java``.
        # A plain substring check used to fabricate precisely that attribution.
        # The trailing boundary deliberately excludes ``.`` from the disallowed
        # set (unlike the leading one) - free-form prose (e.g. a Developer's own
        # FIX ANALYSIS text, read by extract_self_diagnosed_files()) routinely
        # ends a sentence with "...the real issue is in Config.json." and a
        # sentence-final period must not suppress an otherwise-real match.
        path_named = bool(re.search(
            rf"(?<![\w.-]){re.escape(filepath)}(?![\w-])", scan_text,
        ))
        basename_named = bool(basename and re.search(
            rf"(?<![\w.-]){re.escape(basename)}(?![\w-])", scan_text,
        ))
        # A bare stem match (the filename with its extension stripped) catches
        # prose that names the TYPE, not the FILE - found live, 2026-08-21
        # (protocol_encoder_java): the Developer's own FIX ANALYSIS said "the
        # Protocol class ... does not have the expected methods and
        # constructor" and never once spelled "Protocol.java", so the
        # extension-anchored basename check above missed it entirely and the
        # self-diagnosis redirect this feeds (extract_self_diagnosed_files)
        # silently failed to fire, leaving a targeted retry stuck re-editing
        # the wrong file (ProtocolDemo.java, where the compiler error
        # surfaced) instead of the file that actually needed the fix.
        # Deliberately narrow, not a blanket "match any bare word": gated on
        # the stem being TitleCase (stem[0].isupper()) and at least 3 chars.
        # TitleCase-stem-equals-type-name is a real, load-bearing convention
        # in Java/C#/C++/Kotlin (Protocol.java <-> class Protocol) but not in
        # Python/Ruby/JS, where the module filename and the type name are
        # different tokens by convention (protocol.py's class is still
        # `Protocol`, but the FILE's own stem is lowercase `protocol`) - so
        # this fallback naturally self-limits to the languages/conventions
        # where it's actually reliable signal, rather than special-casing by
        # language. The length/case guard also keeps a short or lowercase
        # word ("the protocol used here", "the db connection") from being
        # misread as naming a specific file.
        stem = os.path.splitext(basename)[0]
        stem_named = bool(
            stem and len(stem) >= 3 and stem[0].isupper()
            and re.search(rf"(?<![\w.-]){re.escape(stem)}(?![\w-])", scan_text)
        )
        if path_named or basename_named or stem_named:
            implicated.append(filepath)
    return implicated


def find_locator_files_outside_known_scope(error_text: str, known_files: Iterable[str]) -> List[str]:
    """Companion to extract_implicated_files() above - returns the basenames a
    real file:line locator named that matched NO known file, or [] when every
    located file is recognized (or there was no locator at all). Used to turn
    the same live incident that function's own docstring describes into a
    clear, actionable message instead of a silent full-set fallback: stale
    content left over in a workspace from an earlier, unrelated run (a
    different package layout, a differently-named entrypoint) can get swept
    into a fresh attempt's compile scope by the worktree sync while never
    being part of state.all_files_written or ctx.established_files - the
    compiler's own precise locator already says exactly which file(s), this
    just surfaces that instead of discarding it once extract_implicated_files()
    has already decided not to trust it for targeting."""
    basenames = {basename for basename, _line in extract_error_source_locations(error_text)}
    if not basenames:
        return []
    known_basenames = {os.path.basename(f) for f in known_files}
    return sorted(basenames - known_basenames)


LOCATOR_MEMBER_SCAN_BOUND_EXCEEDED = "<workspace member scan bound exceeded>"
# The one set both locator resolvers below hand to candidate_member_paths: it prunes ONLY the parked root classes' legacy walk (a Git-backed
# root is listed from its canonical bound tree and ignores it). Unchanged values, moved from resolve_repository_locator_files.
_PARKED_ROOT_PRUNED_DIRECTORIES = frozenset({
    ".git", ".kriya", ".pytest_cache", "__pycache__", "node_modules",
    "target", "build", "dist", ".venv", "venv",
})


def resolve_unique_locator_artifacts(error_text: str, workspace_path: str, *, max_files_scanned: int = 20_000) -> Tuple[List[str], List[str]]:
    """Locator evidence as MUTATION-GRADE artifact identity (VERIFIER-SEMANTIC-AUTHORITY-001, owner ruling 2026-11-14): ``(the canonical
    workspace-relative member paths the gate's own locators uniquely identify, the locators that match more than one member)``.

    ``_resolve_file_locations`` reduces every locator to a basename and returns EVERY known file sharing it: right for showing source context,
    not for deciding whose file may be repaired. Here a locator resolves only against the candidate tree's authoritative members
    (``candidate_member_paths``: the canonical bound tree of a Git-backed root), never a subset the unit wrote:
    - a locator that carries a path (the javac shape) resolves to the member it equals, or the ONE member it ends with (a container prefix such
      as ``/kriya/workspace/`` is not part of the member path);
    - a bare file name (a JVM stack frame) resolves only when exactly ONE member has that name;
    - no member matches: nothing (a JDK or library frame is not a workspace artifact);
    - more than one member matches: ambiguous - reported, never resolved by order, by line number or by which file the unit wrote.
    A tree too large to scan within the bound resolves nothing and reports the bound as ambiguity."""
    raw_locators: List[str] = []
    for match in _ERROR_LOCATION_PATTERN.finditer(error_text or ""):
        raw = (match.group("jc_file") or match.group("jt_file") or match.group("py_file") or match.group("pc_file") or match.group("ps_file")
               or match.group("cs_file"))
        raw = raw.replace("\\", "/")
        if raw not in raw_locators:
            raw_locators.append(raw)
    if not raw_locators:
        return [], []
    wanted = {os.path.basename(raw) for raw in raw_locators}
    by_basename: Dict[str, List[str]] = {}
    scanned = 0
    for relative in candidate_member_paths(workspace_path, _PARKED_ROOT_PRUNED_DIRECTORIES):
        scanned += 1
        if scanned > max_files_scanned:
            return [], [LOCATOR_MEMBER_SCAN_BOUND_EXCEEDED]
        member = relative.replace("\\", "/")
        if os.path.basename(member) not in wanted:
            continue
        full_path = os.path.join(workspace_path, relative)
        if os.path.isfile(full_path) and not os.path.islink(full_path):
            by_basename.setdefault(os.path.basename(member), []).append(member)
    resolved: List[str] = []
    ambiguous: List[str] = []
    for raw in raw_locators:
        members = sorted(set(by_basename.get(os.path.basename(raw), ())))
        if "/" in raw:
            exact = [member for member in members if member == raw]
            members = exact or [member for member in members if raw.endswith("/" + member)]
            if len(members) > 1:
                # nested suffixes of one reported path (``a/X.java`` and ``X.java`` both end ``/w/a/X.java``): which root the path was reported
                # under is not known here, so the path identifies none of them
                ambiguous.append(raw)
                continue
        if len(members) == 1:
            resolved.append(members[0])
        elif len(members) > 1:
            ambiguous.append(raw)
    return sorted(set(resolved)), sorted(set(ambiguous))


def resolve_repository_locator_files(
    error_text: str,
    workspace_path: str,
    known_files: Iterable[str],
    *,
    max_files_scanned: int = 20_000,
) -> List[str]:
    """Resolve precise failure locators to unique existing repository files.

    This is a bounded, local re-grounding step for terminal regression
    failures that name an implementation file outside the current repair set.
    It never guesses between duplicate basenames and never reads file content:
    only a unique on-disk match for a real file:line locator is returned.
    """
    located_basenames = {
        basename for basename, _line in extract_error_source_locations(error_text)
    }
    known_basenames = {os.path.basename(path) for path in known_files}
    unresolved = located_basenames - known_basenames
    if not unresolved:
        return []

    excluded_dirs = _PARKED_ROOT_PRUNED_DIRECTORIES
    matches: Dict[str, List[str]] = {basename: [] for basename in unresolved}
    scanned = 0
    # W3-3 unit U1: a Git-backed candidate's files are its canonical bound tree (a tracked ``build/`` source is a member, a git-ignored output is not; a tree Git
    # cannot list is the typed ``BoundTreeError``, never "no file"). ``excluded_dirs`` prunes ONLY the parked root classes' legacy walk (pre-bootstrap non-Git
    # workspace, scoped-snapshot sandbox) - UNCHANGED, not endorsed.
    for relative in candidate_member_paths(workspace_path, excluded_dirs):
        scanned += 1
        if scanned > max_files_scanned:
            return []
        filename = os.path.basename(relative)
        if filename not in unresolved:
            continue
        full_path = os.path.join(workspace_path, relative)
        if not os.path.isfile(full_path) or os.path.islink(full_path):
            continue
        matches[filename].append(relative)

    return sorted(
        paths[0] for paths in matches.values() if len(paths) == 1
    )


def resolve_failing_test_files(
    test_ids: Iterable[str],
    workspace_path: str,
    *,
    max_files_scanned: int = 20_000,
) -> Dict[str, Optional[str]]:
    """REGRESSION-DIFFERENTIAL-ATTRIBUTION-001: test identity -> the unique repository test file that declares it, or None.

    A pytest node id names its file (``tests/test_x.py::test_y``). A JVM identity is ``Class.method`` with the class fully qualified
    (JUnit XML) or simple (console summary): a qualified class must be the file at its package path, a simple one the ONLY test file
    of that name. Never a guess between duplicate names; no file content is read here."""
    resolved: Dict[str, Optional[str]] = {}
    wanted_suffix: Dict[str, str] = {}
    wanted_basename: Dict[str, str] = {}
    for test_id in test_ids:
        resolved[test_id] = None
        if "::" in test_id:
            path = test_id.split("::", 1)[0]
            full = os.path.join(workspace_path, path)
            if path and not os.path.isabs(path) and ".." not in path.split("/") and os.path.isfile(full) and not os.path.islink(full):
                resolved[test_id] = path
            continue
        if "." not in test_id:
            continue
        owner = test_id.rsplit(".", 1)[0]
        if "." in owner:
            wanted_suffix[test_id] = owner.replace(".", "/") + ".java"
        else:
            wanted_basename[test_id] = owner + ".java"
    if not wanted_suffix and not wanted_basename:
        return resolved
    by_suffix: Dict[str, List[str]] = {suffix: [] for suffix in wanted_suffix.values()}
    by_basename: Dict[str, List[str]] = {name: [] for name in wanted_basename.values()}
    scanned = 0
    for relative in candidate_member_paths(workspace_path, _PARKED_ROOT_PRUNED_DIRECTORIES):
        scanned += 1
        if scanned > max_files_scanned:
            return resolved
        if not relative.endswith(".java") or classify_file_role(relative) is not FileRole.TEST:
            continue
        full = os.path.join(workspace_path, relative)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        normalized = relative.replace(os.sep, "/")
        for suffix, found in by_suffix.items():
            if normalized == suffix or normalized.endswith("/" + suffix):
                found.append(normalized)
        found = by_basename.get(os.path.basename(normalized))
        if found is not None:
            found.append(normalized)
    for test_id, suffix in wanted_suffix.items():
        if len(by_suffix[suffix]) == 1:
            resolved[test_id] = by_suffix[suffix][0]
    for test_id, name in wanted_basename.items():
        if len(by_basename[name]) == 1:
            resolved[test_id] = by_basename[name][0]
    return resolved

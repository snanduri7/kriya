"""Bounded, tool-using recovery loop for a compile-gate (or, since
2026-08-22, run-verification) failure - the one place in the Developer +
Quality Gates cycle (kriya/workflow/attempt.py) where the model gets a
chance to diagnose and fix its own mistake using live tool feedback (a real
compile error, real file content, real dependency/classpath ground truth)
before the attempt gives up and falls back to a full regeneration.

Deliberately narrow, built on a specific, live-tested boundary (see
spikes/tool_call_developer/README.md): native tool-calling on local models
is reliable for SMALL tool-call arguments, unreliable for large ones (a
whole file's content). Every tool here is small-argument by construction -
no tool ever carries full file content as an argument. Full-file
materialization stays exactly where it already lived: apply_anchored_edits()
(kriya/workflow/edit_safety.py), reused here unmodified, the same mechanical
step attempt.py's own normal edit path already goes through.

Widened 2026-08-22 from 4 source-editing tools to 8: the original 4
(read_file/list_files/apply_patch/recompile) can only ever ground a fix in
files physically inside the workspace - structurally unable to help with a
mismatch against an EXTERNAL dependency's real API shape, or a build-layout
question that isn't really about any one file's content at all. Rather than
hand-writing another one-off deterministic Python function per newly
discovered ground-truth gap (unbounded - the whole reason this widening
exists), the new tools (list_dependencies, inspect_class,
resolve_missing_dependency) give the model a way to
check ANY such gap against reality itself, generalizing rather than
enumerating. (list_compiled_output was removed 2026-12-14, live run
20261214T201414-362d9aff: every build check runs in a disposable gate view
(OI-142), so the worktree's target/classes it listed was always empty and it
told the model "nothing was actually compiled" right after a passing check.
The compile gate itself detects a build that compiled nothing.)

Opt-in via autonomy.self_correction_loop_enabled (default False) - this
module is only ever imported when the flag is on (see the call sites in
attempt.py), so it costs nothing when disabled."""
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from kriya.core.llm import LLMClient
from kriya.policy.errors import PolicyDeniedError
from kriya.policy.filesystem import AuthorizedFileWriter
from kriya.tools.classpath_index import compile_classpath_note
from kriya.tools.resolver import resolve_maven_class
from kriya.tools.validate import (
    ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES,
    PolymorphicValidator,
    dependency_absence_message,
    get_pom_dependencies,
)
from kriya.workflow import adaptive_developer as _adaptive
from kriya.workflow.context_budget import conversation_tokens
from kriya.workflow.edit_safety import (
    FileRevisionConflict,
    apply_anchored_edits,
)
from kriya.workflow.file_integrity import (
    FileIntegrityError,
    display_text,
    file_raw_digest,
    load_snapshot,
    require_unchanged,
)
from kriya.workflow.semantic_region_authority import (
    AuthorizedSemanticRegion,
    find_unauthorized_semantic_changes,
)

logger = logging.getLogger(__name__)

def _repair_system_prompt(failure_label: str, validation_tool_name: str, lookup_offered: bool = True) -> str:
    return (
    f"You are helping fix a {failure_label} in a sandboxed project workspace. "
    "You have a SMALL set of tools - use them to diagnose and fix the failure, "
    "then verify your fix actually worked.\n"
    "Rules:\n"
    "- apply_patch edits must be SMALL, targeted search/replace pairs - never "
    "paste a whole file's content into 'search' or 'replace'. Include just "
    "enough surrounding text in 'search' to match exactly once.\n"
    "- You can only read/patch files already listed as being in the sandbox - "
    "you cannot create new files here.\n"
    "- Never guess a class's package, constructor, or method signature, and "
    "never invent a dependency coordinate from memory - use inspect_class"
    + (", list_dependencies, and resolve_missing_dependency" if lookup_offered else " and list_dependencies")
    + " to check the REAL ground truth first.\n"
    f"- After applying a patch, call {validation_tool_name} to check whether it actually "
    f"fixed the failure. Do not assume a patch worked without {validation_tool_name}.\n"
    f"- If {validation_tool_name} succeeds, stop calling tools and reply with a short plain-"
    "text confirmation."
    )

READ_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": (
            "Read the current full content of a file already written in this "
            "attempt's sandbox, to see its real, current state before proposing "
            "a fix."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "filepath": {
                    "type": "string",
                    "description": "Path relative to the project root, e.g. 'src/main/java/App.java'.",
                }
            },
            "required": ["filepath"],
        },
    },
}

LIST_FILES_TOOL = {
    "type": "function",
    "function": {
        "name": "list_files",
        "description": (
            "List files currently written in this attempt's sandbox (optionally "
            "filtered by a substring), to check real directory layout before "
            "diagnosing a compile error."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "filter": {
                    "type": "string",
                    "description": 'Optional substring to filter paths by. Omit or pass "" to list everything.',
                }
            },
            "required": [],
        },
    },
}

APPLY_PATCH_TOOL = {
    "type": "function",
    "function": {
        "name": "apply_patch",
        "description": (
            "Apply one or more small search/replace edits to a single file "
            "already in the sandbox. Each edit's 'search' text must match "
            "EXACTLY ONCE in the file's current content - include enough "
            "surrounding context to make it unique. Do not pass full file "
            "content; pass only the minimal changed region(s)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "filepath": {"type": "string"},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "search": {
                                "type": "string",
                                "description": "Exact existing text to find (small, a few lines).",
                            },
                            "replace": {
                                "type": "string",
                                "description": "Text to replace it with.",
                            },
                        },
                        "required": ["search", "replace"],
                    },
                },
            },
            "required": ["filepath", "edits"],
        },
    },
}

RECOMPILE_TOOL = {
    "type": "function",
    "function": {
        "name": "recompile",
        "description": (
            "Re-run the project's compile check against the current sandbox "
            "state. Call this after applying a patch to see if the fix worked. "
            "Takes no arguments."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

LIST_DEPENDENCIES_TOOL = {
    "type": "function",
    "function": {
        "name": "list_dependencies",
        "description": (
            "List this project's directly declared dependencies (from pom.xml), "
            "as 'groupId:artifactId' pairs. Use this to check whether something "
            "is already a declared dependency before assuming it needs to be "
            "added, or before guessing at an external class's real package."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

INSPECT_CLASS_TOOL = {
    "type": "function",
    "function": {
        "name": "inspect_class",
        "description": (
            "Look up the REAL, ground-truth shape of a class by its fully-"
            "qualified name (e.g. 'com.example.Protocol' or "
            "'org.apache.ignite.Ignition') - not a guess from memory. If it's "
            "a class already written in this sandbox (or a build-generated "
            "source of this run), returns its real source. For a class of an "
            "external dependency it returns the real public signatures only "
            "where this Kriya version can inspect dependency classes, and "
            "otherwise says so: that is never evidence the class is missing "
            "(the build check is). Use this BEFORE assuming a class's package, "
            "constructor signature, or method names."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "fully_qualified_name": {
                    "type": "string",
                    "description": "e.g. 'com.example.Protocol' or 'org.apache.ignite.Ignition'.",
                }
            },
            "required": ["fully_qualified_name"],
        },
    },
}

RESOLVE_MISSING_DEPENDENCY_TOOL = {
    "type": "function",
    "function": {
        "name": "resolve_missing_dependency",
        "description": (
            "Search Maven Central for the real groupId/artifactId/version "
            "coordinate of a fully-qualified class or package that appears to "
            "be genuinely missing (not already declared - check "
            "list_dependencies first - and not found by inspect_class). Use "
            "this before inventing a coordinate from memory."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "A fully-qualified class or package name, e.g. 'org.apache.qpid.jms.JmsConnectionFactory'.",
                }
            },
            "required": ["symbol"],
        },
    },
}

WRITE_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": (
            "Create one NEW file with its complete content. Only for the files you are told you may create (the approved plan's new "
            "files); you may call it again for a file you created in this conversation to replace its content. Existing files are "
            "edited with apply_patch, never with write_file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "filepath": {"type": "string", "description": "Path relative to the project root, exactly as listed under 'Files you may create'."},
                "content": {"type": "string", "description": "The file's complete content."},
            },
            "required": ["filepath", "content"],
        },
    },
}

RETEST_TOOL = {
    "type": "function",
    "function": {
        "name": "retest",
        "description": (
            "Run the project's tests against the current sandbox state (the contained test gate Kriya uses) and see the real result. "
            "Takes no arguments."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

_TEST_OUTPUT_SHOWN = 8000


def _test_execution_line(report: Any) -> str:
    """One truthful line about WHICH tests ran (the structured report of exactly this invocation), never inferred from console text."""
    if report is None:
        return "[tests: no structured test report]"
    read = report.get if isinstance(report, Mapping) else (lambda key, default=None: getattr(report, key, default))
    completeness = getattr(read("completeness"), "value", read("completeness"))
    reason = getattr(read("reason"), "value", read("reason"))
    return f"[tests: {read('cases', '?')} case(s) in the structured report, completeness {completeness}" + (f", {reason}" if reason else "") + "]"


def _validation_tool(name: str, description: str) -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }


PURPOSE_REPAIR, PURPOSE_DEVELOP = _adaptive.PURPOSE_REPAIR, _adaptive.PURPOSE_DEVELOP
INCIDENT_BUDGET_EXHAUSTED, INCIDENT_RUN_DEADLINE = _adaptive.INCIDENT_BUDGET_EXHAUSTED, _adaptive.INCIDENT_RUN_DEADLINE
# ADAPTIVE-DEVELOPER-001: the loop's two purposes (constants owned by the leaf module kriya/workflow/adaptive_developer.py). "repair"
# (every existing caller, unchanged) fixes one reported failure and ends at the first passing check; "develop" carries a unit's task: a
# passing check mid-conversation does not end it, the model's completion request is answered by a real check of the current bytes.
# A listing of known files shown to the model is bounded; list_files with a filter reaches the rest.
_KNOWN_FILES_SHOWN = 40
_LIST_FILES_SHOWN = 200


def _known_files_hint(known_files: Set[str]) -> str:
    listed = sorted(known_files)
    if len(listed) <= _KNOWN_FILES_SHOWN:
        return str(listed)
    return f"{listed[:_KNOWN_FILES_SHOWN]} ... and {len(listed) - _KNOWN_FILES_SHOWN} more (use list_files with a filter)"


def _develop_system_prompt(validation_tool_name: str, offered: Set[str]) -> str:
    """The develop purpose's rules; a line about a tool appears only when that tool is offered in this conversation."""
    lines = [
        "You are the Developer of one unit of a planned change, working in a sandboxed copy of the project. You work through a "
        "SMALL set of tools and see every result. Find out what the task needs, make the change, check it, and correct it until "
        "the check passes.",
        "Rules:",
        "- Read before you edit: use read_file, list_files, inspect_class and list_dependencies to learn the REAL code, API and "
        "dependency versions. Never guess a class's package, constructor or method signature, or a dependency coordinate.",
    ]
    if offered & {"find_symbol", "find_callers", "search_code", "inspect_member"}:
        lines.append("- To find code you have not seen, use " + ", ".join(sorted(offered & {"find_symbol", "find_callers", "search_code",
                                                                                         "inspect_member"}))
                     + " (the repository's real index), then read_file the file you need.")
    lines.append("- apply_patch edits must be SMALL, targeted search/replace pairs copied exactly from the file - never a whole file. "
                 "You may only patch the files you are told are writable.")
    if "write_file" in offered:
        lines.append("- Create a new file only with write_file, only for the files you are told you may create, with its complete content.")
    else:
        lines.append("- You cannot create files in this unit.")
    lines.append(f"- Call {validation_tool_name} to run the project's build check. Do not assume an edit worked without it.")
    if "retest" in offered:
        lines.append("- Call retest to run the project's tests when the task's behaviour is covered by tests.")
    if "run_app" in offered:
        lines.append("- Call run_app to run the application exactly as Kriya verifies it and see its real output (the person may have to "
                     "approve the command first; if it is not approved nothing runs). Use it when the task is about what the running "
                     "application does.")
    lines.append("- When the task is done and the check passes, stop calling tools and reply with a short plain-text summary. Kriya then "
                 "checks the result itself: your summary is not accepted as proof.")
    return "\n".join(lines)


@dataclass
class SelfCorrectionResult:
    """What run_self_correction_loop() hands back to attempt.py. attempt.py
    remains the sole owner of GenerationState mutation - this module never
    touches state.* directly, matching the rest of the retry-loop's module
    split (edit_safety.py, retry_strategy.py, etc. are all pure functions
    over their own inputs)."""

    resolved: bool
    turns_used: int
    final_compile_output: str
    # filepath -> new content, for every file actually modified this loop -
    # already written to disk by the time this is returned (recompile() has
    # to see them), kept here too so a caller can record exactly what changed.
    modified_files: Dict[str, str] = field(default_factory=dict)
    # every tool call + its result this loop made, for gate_outcomes/traces.db
    transcript: List[Dict[str, Any]] = field(default_factory=list)
    # Optional-loop failures are returned as secondary incidents. They are
    # never raised over the authoritative compile failure.
    incidents: List[Dict[str, str]] = field(default_factory=list)
    # Readable-but-not-writable files the model attempted to patch. The
    # caller converts this deterministic ownership conflict into plan-level
    # recovery instead of allowing a micro-loop to bypass subtask scope.
    scope_conflict_files: List[str] = field(default_factory=list)
    # AGENTIC-CORE D3: filepath -> the raw revision AuthorizedFileWriter returned for this loop's LAST write of it (the
    # bytes this loop authored, whatever the outcome). The caller binds exactly these into candidate authority
    # (candidate_transaction.bind_self_correction_writes) - never the decoded text above, never a fresh read of the disk.
    written_revisions: Dict[str, str] = field(default_factory=dict)
    # ADAPTIVE-DEVELOPER-002: every operation the loop refused without writing (tool, path, reason code) - an unplanned creation, a denied
    # write - recorded for the run's evidence; the conversation continued.
    refused_operations: List[Dict[str, str]] = field(default_factory=list)


def _to_openai_tool_call_dicts(tool_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Reconstructs the OpenAI wire-format tool_calls list (id/type/function
    with a JSON-string arguments field) for the assistant message we append to
    the running conversation - LLMClient.complete_with_tools() already decoded
    arguments into a dict for the caller's convenience, but the message history
    sent back on the NEXT turn needs the original wire shape."""
    import json

    return [
        {
            "id": tc["id"],
            "type": "function",
            "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"])},
        }
        for tc in tool_calls
    ]


_EDITS_ALLOWED_CONTROL_CHARACTERS = frozenset("\n\r\t")


def _decode_stringified_edits(value: str) -> Tuple[Optional[List[Dict[str, str]]], Optional[str]]:
    """QWEN-TOOL-ARGUMENTS-001 (owner probe self-correction-6turn-live-20261127T131509Z, owner GO 2026-11-27): the pinned Qwen sent
    apply_patch's 'edits' as a STRING holding one JSON array whose string values carry raw line breaks (0x0A) - the code being patched -
    which strict JSON forbids; both payloads were rejected as "requires a non-empty 'edits' list". Exactly one narrow representation is
    accepted: no control character other than LF/CR/TAB, ONE json.loads(strict=False), and the result must be a non-empty list of objects
    holding exactly string 'search' and 'replace'. It then goes through the unchanged validation. Errors name the shape, never the payload."""
    if any(ord(ch) < 0x20 and ch not in _EDITS_ALLOWED_CONTROL_CHARACTERS for ch in value):
        return None, ("ERROR: apply_patch 'edits' arrived as a string containing control characters other than line feed, carriage return "
                      "or tab; send 'edits' as a JSON array of {\"search\": ..., \"replace\": ...} objects.")
    try:
        decoded = json.loads(value, strict=False)
    except ValueError:
        return None, ("ERROR: apply_patch 'edits' arrived as a string that is not one JSON array; send 'edits' as a JSON array of "
                      "{\"search\": ..., \"replace\": ...} objects.")
    if (not isinstance(decoded, list) or not decoded
            or not all(isinstance(item, dict) and set(item) == {"search", "replace"}
                       and isinstance(item["search"], str) and isinstance(item["replace"], str) for item in decoded)):
        return None, (f"ERROR: apply_patch 'edits' arrived as a string whose JSON is a {type(decoded).__name__}, not a non-empty list of "
                      "objects holding exactly string 'search' and 'replace'.")
    return decoded, None


def _inspect_generated_type(fqcn: str, worktree_path: str, files_in_scope: List[str],
                            baseline_contents: Optional[Dict[str, str]]) -> Optional[str]:
    """SELF-CORRECTION-GENERATED-REACH-001 (owner self-correction probe 2026-11-27: inspect_class VetsApi answered "not a file ... could not
    be resolved" for the generated interface the candidate implements; the model spent its remaining turns hunting). A type the run's build
    generated is read from the run's captured snapshot (kriya/core/attempt_evidence/generated_sources.py) - the same source and read authority the
    Developer investigation uses - and rendered by the generated-contract renderer: complete declarations of the type's methods that the
    in-scope file's CHANGED methods implement (against ``baseline_contents``) and of every same-type member those or the file call; exact
    signatures of the rest. Labelled read-only build output. None: not a captured generated type (the caller's other paths decide)."""
    from kriya.code_intel.service import parse_text
    from kriya.core.attempt_evidence.generated_sources import current_snapshot
    from kriya.policy.filesystem import AuthorizedFileReader
    from kriya.workflow.generated_contracts import generated_type_path, render_generated_type

    snapshot = current_snapshot()
    path = generated_type_path(snapshot, fqcn) if snapshot is not None else None
    if path is None:
        return None
    try:
        AuthorizedFileReader(worktree_path).raise_if_denied(os.path.join(worktree_path, path))
    except PolicyDeniedError as denial:
        return f"ERROR: {denial}"
    target, target_text, methods, changed = "", "", [], []
    for relative in files_in_scope:
        if not relative.endswith(".java"):
            continue
        try:
            with open(os.path.join(worktree_path, relative), "r", encoding="utf-8") as handle:
                current = handle.read()
        except OSError:
            continue
        if fqcn.rsplit(".", 1)[-1] not in current:
            continue
        target, target_text = relative, current
        baseline = (baseline_contents or {}).get(relative) or ""
        before_sources: Dict[str, Set[str]] = {}
        for symbol in parse_text(relative, baseline).symbols:
            if symbol.is_callable:
                before_sources.setdefault(symbol.name, set()).add(_symbol_text(baseline, symbol))
        for symbol in parse_text(relative, current).symbols:
            if symbol.is_callable:
                methods.append(symbol.name)
                if _symbol_text(current, symbol) not in before_sources.get(symbol.name, set()):
                    changed.append(symbol.name)
        break
    rendered = render_generated_type(worktree_path, snapshot, path, target=target, target_text=target_text,
                                     target_methods=methods, focus_text=" ".join(changed))
    if rendered is None:
        return f"'{fqcn}' is a build-generated source of this run ({path}) but it did not parse completely, so its declaration cannot be shown."
    return (f"'{fqcn}' is BUILD-GENERATED (read-only build output, not a sandbox file - you cannot edit it; captured from the "
            f"'{snapshot.gate}' gate build): {path}\n{rendered}")


def _symbol_text(text: str, symbol: Any) -> str:
    data = text.encode("utf-8")
    return data[symbol.declaration.start_byte:symbol.declaration.end_byte].decode("utf-8", "replace")


def _dispatch_tool_call(
    call: Dict[str, Any],
    worktree_path: str,
    validator: PolymorphicValidator,
    files_in_scope: List[str],
    writable_files: Set[str],
    active_code_context: str,
    modified_files: Dict[str, str],
    read_files: Set[str],
    observed_revisions: Dict[str, str],
    scope_conflict_files: Set[str],
    validation_tool_name: str = "recompile",
    target_test: Optional[str] = None,
    authorized_semantic_regions: Sequence[AuthorizedSemanticRegion] = (),
    strict_existing_java_files: bool = False,
    baseline_contents: Optional[Dict[str, str]] = None,
    check_files: Optional[List[str]] = None,
    creatable_files: Sequence[str] = (),
    refused_operations: Optional[List[Dict[str, str]]] = None,
    retest_offered: bool = False,
) -> str:
    """Executes one tool call and returns the string fed back to the model as
    the tool result. Every branch is small-argument-in, small-string-out -
    read_file/apply_patch never return/accept more than one file's worth of
    content. Reads are checked against files_in_scope/modified_files; writes
    are separately checked against writable_files (strict allowlists, not
    sanitized arbitrary paths) before touching disk.

    read_files (mutated in place, owned by the caller's per-loop scope) tracks
    which files this conversation has genuinely seen the real content of via
    read_file - see apply_patch's own use of it below for why this exists."""
    if call.get("argument_error"):
        return f"ERROR: incompatible tool arguments: {call['argument_error']}"
    name = call["name"]
    args = call["arguments"] if isinstance(call["arguments"], dict) else {}
    known_files = set(files_in_scope) | set(modified_files.keys())

    if name == "read_file":
        filepath = args.get("filepath")
        if not filepath or filepath not in known_files:
            return f"ERROR: '{filepath}' is not a file in this attempt's sandbox. Known files: {_known_files_hint(known_files)}"
        read_files.add(filepath)
        # QWEN-TOOL-ARGUMENTS-001: read_file's schema has only 'filepath'; an argument it does not support (live: 'lines') is said to be
        # ignored, never silently - the whole authorized file follows.
        ignored = sorted(set(args) - {"filepath"})
        notice = (f"NOTE: read_file does not support {', '.join(repr(a) for a in ignored)}; that argument was not honored - the whole file "
                  "follows.\n") if ignored else ""
        if filepath in modified_files:
            return notice + modified_files[filepath]
        full_path = os.path.join(worktree_path, filepath)
        if not os.path.exists(full_path):
            return f"ERROR: '{filepath}' is listed as written but not found on disk."
        snapshot = load_snapshot(full_path)
        observed_revisions[filepath] = snapshot.raw_sha256
        return notice + display_text(snapshot.raw_bytes)

    if name == "list_files":
        substring = args.get("filter") or ""
        matches = sorted(f for f in known_files if substring in f)
        if len(matches) > _LIST_FILES_SHOWN:
            return "\n".join(matches[:_LIST_FILES_SHOWN]) + f"\n... and {len(matches) - _LIST_FILES_SHOWN} more (narrow the filter)"
        return "\n".join(matches) if matches else "(no files match)"

    if name == "list_dependencies":
        deps = get_pom_dependencies(os.path.join(worktree_path, "pom.xml"))
        return "\n".join(deps) if deps else "(no pom.xml, or no dependencies declared)"

    if name == "inspect_class":
        fqcn = args.get("fully_qualified_name")
        if not fqcn:
            return "ERROR: inspect_class requires 'fully_qualified_name'."
        simple_name = fqcn.rsplit(".", 1)[-1]
        workspace_matches = sorted(
            f for f in known_files
            if f.endswith(".java") and f.rsplit("/", 1)[-1] == f"{simple_name}.java"
        )
        if len(workspace_matches) == 1:
            return _dispatch_tool_call(
                {"name": "read_file", "arguments": {"filepath": workspace_matches[0]}},
                worktree_path, validator, files_in_scope, writable_files, active_code_context,
                modified_files, read_files, observed_revisions, scope_conflict_files,
                validation_tool_name, target_test,
            )
        if len(workspace_matches) > 1:
            return (
                f"'{simple_name}' matches multiple files already in this sandbox: "
                f"{', '.join(workspace_matches)} - use read_file with the exact path you mean."
            )
        generated = _inspect_generated_type(fqcn, worktree_path, files_in_scope, baseline_contents)
        if generated is not None:
            return generated
        external_api = validator.inspect_external_class(fqcn)
        if external_api:
            return external_api
        from kriya.core.attempt_evidence.generated_sources import current_snapshot

        snapshot = current_snapshot()
        if snapshot is not None and snapshot.truncated:
            where = (f"'{fqcn}' is not a file in this sandbox and not among the captured build-generated sources (that capture is "
                     "INCOMPLETE: the build produced more generated sources than are kept, so it may still exist)")
        else:
            where = f"'{fqcn}' is not a file in this sandbox, not a build-generated source of this run"
        if getattr(validator, "external_class_inspection_supported", False) is not True:
            # DEPENDENCY-CLASS-INSPECTION-001 (live run 20261214T201414-362d9aff): the dependency lookup is unavailable (S8:
            # resolve_maven_classpath always returns None), so its None says nothing about the class. A capability limit, never a
            # claim that the class is missing or that the project's dependencies are broken.
            # ADAPTIVE-DEPENDENCY-API-001: the dependency lookup answers from the class index of the last build check of the CURRENT build
            # files; with none (no check yet in this conversation, a non-Maven build, or the build files changed since) it says nothing.
            return (f"{where}. The classes of the project's dependencies can be looked up only after a build check of the current build files "
                    f"(none yet in this conversation, the build files changed since, or this build tool is not indexed), so this says NOTHING about "
                    f"whether the class exists in them: call {validation_tool_name} (the real build check, which also lists the resolved classes), "
                    "then inspect_class again.")
        return (
            f"{where}, and its real shape could not be resolved from the project's dependencies (is it declared and does the "
            "project's classpath actually resolve? try list_dependencies"
            + (" or resolve_missing_dependency)." if getattr(validator, "dependency_lookup_allowed", False) else ").")
        )

    if name == "resolve_missing_dependency":
        symbol = args.get("symbol")
        if not symbol or "." not in symbol:
            return (
                "ERROR: resolve_missing_dependency requires a fully-qualified class or package "
                "name (containing a '.'), not a bare simple name - a bare name matches too many "
                "unrelated libraries to be useful."
            )
        last_segment = symbol.rsplit(".", 1)[-1]
        query_type = "fc" if last_segment[:1].isupper() else "g"
        allow_external_lookup = bool(validator.dependency_lookup_allowed)       # B2: the egress authority's decision
        if not allow_external_lookup:
            return (
                "External dependency lookup is disabled by the egress policy (local-only, web-lookup or offline mode); "
                "use project-local dependencies and classpath evidence instead."
            )
        coord = resolve_maven_class(
            symbol, query_type, allow_external_lookup=allow_external_lookup,
        )
        if not coord and query_type == "fc":
            coord = resolve_maven_class(
                symbol, "g", allow_external_lookup=allow_external_lookup,
            )
        if not coord:
            return f"No Maven Central match found for '{symbol}'."
        return (
            f"'{symbol}' -> {coord['groupId']}:{coord['artifactId']}:{coord['version']}\n"
            f"<dependency>\n    <groupId>{coord['groupId']}</groupId>\n"
            f"    <artifactId>{coord['artifactId']}</artifactId>\n"
            f"    <version>{coord['version']}</version>\n</dependency>"
        )

    if name == "apply_patch":
        filepath = args.get("filepath")
        edits = args.get("edits")
        if not filepath or filepath not in known_files:
            return f"ERROR: '{filepath}' is not a file in this attempt's sandbox - cannot patch a file that doesn't exist here. Known files: {_known_files_hint(known_files)}"
        if filepath not in writable_files:
            scope_conflict_files.add(filepath)
            return (
                f"PLAN_SCOPE_INSUFFICIENT: '{filepath}' is readable for diagnosis but is not "
                f"inside this subtask's approved writable scope: {sorted(writable_files)}"
            )
        if isinstance(edits, str):
            edits, edits_error = _decode_stringified_edits(edits)
            if edits_error:
                return edits_error
        if not isinstance(edits, list) or not edits:
            return "ERROR: apply_patch requires a non-empty 'edits' list, each with 'search' and 'replace'."

        # FILE-INTEGRITY-CONTRACT-001: the patch applies to one raw snapshot,
        # bound to the revision the conversation last observed, and the exact
        # resulting bytes (original BOM/line endings kept) are written.
        full_path = os.path.join(worktree_path, filepath)
        if not os.path.exists(full_path):
            return f"ERROR: '{filepath}' is listed as written but not found on disk."
        snapshot = load_snapshot(full_path)
        expected_revision = observed_revisions.get(filepath, snapshot.raw_sha256)
        try:
            require_unchanged(snapshot, expected_revision)
            orig_text = snapshot.text
        except FileIntegrityError as integrity_ex:
            return f"ERROR: {integrity_ex}. Re-read the file before submitting another patch."

        # Found live, 2026-08-17 (ignite_qpid_person, run b-10m): apply_patch's
        # OWN edit-application already re-reads the real, current, full file
        # content as orig_text (from disk or modified_files, identical to
        # what read_file just returned) - fully grounded. But it then passed
        # `active_code_context` (a snapshot fixed at the START of this
        # conversation, possibly skeletonized for token budget, never updated
        # as read_file gets called mid-loop) as apply_anchored_edits'
        # shown_context check, which independently re-validates the search
        # block against THAT stale snapshot. A model that called read_file,
        # was shown the real current content, and copied its search block
        # exactly from what it just read could still get rejected with
        # "elided in the skeletonized context and not shown to the model" -
        # false, it WAS shown, just through a different, more current channel
        # than the one this check was comparing against. Confirmed live: the
        # self-correction model read PersonDemoApp.java, correctly diagnosed
        # the cast issue, and proposed an exact, grounded fix that got
        # rejected by this stale-context check before ever reaching
        # recompile. Once a file has been read (or already modified) THIS
        # conversation, its own real content is strictly more current and
        # trustworthy evidence than the original prompt-time snapshot, so the
        # skeletonized-context check is skipped entirely for it - the strict
        # exact/unique anchor-matching against the REAL current content
        # (below) still fully protects against a stale or ambiguous edit.
        # For a file NEVER read or modified this conversation, the original
        # check stays exactly as-is - a model guessing at unseen content is
        # still exactly the failure mode this check exists to catch.
        effective_shown_context = "" if (filepath in read_files or filepath in modified_files) else active_code_context
        try:
            new_content = apply_anchored_edits(orig_text, edits, effective_shown_context)
            new_bytes = snapshot.encode(new_content)
        except ValueError as anchor_ex:
            # Fed back to the model as this tool call's result, NOT raised - the
            # whole point of this loop is letting the model retry within its
            # turn budget before attempt.py's own terminal QualityGateFailure.
            # QWEN-TOOL-ARGUMENTS-002 (recorded probe patch: the SEARCH block's first line lost its indentation): the refusal says how to
            # recover, the anchor rule itself is unchanged.
            return (f"ERROR: patch did not apply to '{filepath}': {anchor_ex}. Nothing was changed. Call read_file, then copy each "
                    "SEARCH line exactly as the file has it - including every line's leading indentation - and do not re-send this "
                    "patch unchanged.")

        # CORR-018 general-case closure (2026-09-13, Task 15): self-
        # correction is the one write path in the generation pipeline that
        # previously reached AuthorizedFileWriter.commit_file() below
        # WITHOUT ever passing through attempt.py's own pre-write semantic
        # gate - preferred remediation over relying solely on the terminal
        # recheck (which still runs regardless, see attempt.py's own call
        # sites). Compared against the TRUE workspace baseline
        # (`baseline_contents`, e.g. state.all_original_contents - the
        # content BEFORE this entire generation run, never `orig_text`,
        # which may already reflect this SAME attempt's own earlier
        # developer-written candidate or an earlier self-correction turn) -
        # `baseline_contents` is None for any caller that has not opted in
        # (both attempt.py call sites now do), which keeps this a complete
        # no-op unless explicitly wired, mirroring every other additive gate
        # in this module.
        if baseline_contents is not None:
            baseline_for_check = baseline_contents.get(filepath, orig_text)
            semantic_violations = find_unauthorized_semantic_changes(
                {filepath: baseline_for_check}, {filepath: new_content},
                authorized_semantic_regions, strict_existing_java_files=strict_existing_java_files,
            )
            if semantic_violations:
                detail = "; ".join(f"{v.reason_code}: {v.detail}" for v in semantic_violations)
                # Fed back to the model as this tool call's result, same
                # pattern as an anchor-match failure above - lets the model
                # retry within its own turn budget rather than crashing the
                # whole loop; a model that cannot converge on an authorized
                # fix still falls through to attempt.py's own terminal
                # QualityGateFailure path exactly as before this change.
                return f"ERROR: patch to '{filepath}' rejected - outside authorized semantic scope: {detail}"

        full_path = os.path.join(worktree_path, filepath)
        try:
            # MA4.16 - AuthorizedFileWriter really enforces (raises
            # PolicyDeniedError, not audit-only) workspace containment + a
            # narrow sensitive-path check before this micro-loop's own
            # tool-driven patch reaches disk, using the real worktree_path
            # this call site has always had in scope.
            new_revision = AuthorizedFileWriter(worktree_path).commit_file(
                full_path, new_content, expected_revision=expected_revision, content_bytes=new_bytes,
            )
        except FileRevisionConflict as revision_ex:
            return f"ERROR: {revision_ex}"
        except PolicyDeniedError as denial:
            # Fed back to the model as this tool call's result, same as a
            # revision conflict - a real containment/sensitive-path denial
            # here is a signal the model should stop and reconsider, not a
            # terminal crash of the whole self-correction loop.
            return f"ERROR: {denial}"
        modified_files[filepath] = new_content
        observed_revisions[filepath] = new_revision
        if getattr(validator, "tree_binding", None) is not None:
            validator.tree_binding.authorize(filepath)  # Kriya's own authorized write
        return (
            f"Patch applied to '{filepath}'. Call {validation_tool_name} to verify "
            "it fixed the failure."
        )

    if name == validation_tool_name:
        return _build_check(validator, _check_list(files_in_scope, check_files, modified_files), target_test=target_test,
                            descriptors=_changed_build_descriptors(worktree_path, validator, writable_files, modified_files), worktree_path=worktree_path)

    if name == "write_file" and creatable_files:
        return _write_new_file(args, worktree_path, validator, set(creatable_files), writable_files, modified_files, read_files,
                               observed_revisions, authorized_semantic_regions, strict_existing_java_files, baseline_contents,
                               validation_tool_name, refused_operations if refused_operations is not None else [])

    if name == "retest" and retest_offered:
        result = validator.run_tests()
        output = str(result.get("output", "") or "")
        if len(output) > _TEST_OUTPUT_SHOWN:
            output = f"... ({len(output) - _TEST_OUTPUT_SHOWN} earlier characters not shown)\n" + output[-_TEST_OUTPUT_SHOWN:]
        line = _test_execution_line(result.get("test_execution"))
        return f"{'SUCCESS' if result.get('success') else 'FAILURE'}: {line}\n{output}"

    return f"ERROR: unknown tool '{name}'."


def _changed_build_descriptors(worktree_path: str, validator: Any, writable_files: Iterable[str], modified_files: Dict[str, str]) -> List[str]:
    """ADAPTIVE-DEPENDENCY-CLOSURE-001: the Maven build descriptors (``pom.xml``) of THIS candidate - the ones this conversation wrote, and the ones the unit may
    write whose bytes differ from the pristine workspace (or that it does not have): an earlier conversation or attempt of the unit wrote them. MEASURED
    (rehearsal 20261217 16:01, s1 retry): keyed on this conversation's writes only, a retry's check of the unchanged absent-dependency POM said SUCCESS
    (compile scope) while the gate rejected it again."""
    found = {path for path in modified_files if os.path.basename(path) == "pom.xml"}
    pristine = getattr(validator, "original_workspace_path", None)
    for path in writable_files:
        if os.path.basename(path) != "pom.xml" or path in found:
            continue
        current = os.path.join(worktree_path, path)
        if not os.path.isfile(current):
            continue
        original = os.path.join(pristine, path) if isinstance(pristine, str) else None
        try:
            changed = original is None or not os.path.isfile(original) or file_raw_digest(current) != file_raw_digest(original)
        except OSError:
            changed = True
        if changed:
            found.add(path)
    return sorted(found)


def _classpath_note(validator: Any, output: str, worktree_path: Optional[str]) -> str:
    """ADAPTIVE-DEPENDENCY-API-001 (live run 80297255 s8): under a failed compile, the classes of each unresolved simple name that THIS build's resolved
    classpath holds (``kriya.tools.classpath_index.classpath_hint``); empty when there is no valid index or nothing to say. Informational only."""
    current = getattr(validator, "current_dependency_class_index", None)
    index = current() if callable(current) else None
    if index is None or not isinstance(worktree_path, str):
        return ""
    return compile_classpath_note(index, output, worktree_path)


def _build_check(validator: PolymorphicValidator, files: List[str], *, target_test: Optional[str], descriptors: Sequence[str],
                 worktree_path: Optional[str] = None) -> str:
    """The conversation's build check (recompile / retest of one test), as the tool result string.

    ADAPTIVE-DEPENDENCY-CLOSURE-001 (MEASURED, run 301fb574 s1: ``recompile`` said "Maven compilation succeeded" for a POM whose runtime-scope dependency exists
    in no approved registry; the test gate then stopped the run): when this conversation changed a build descriptor, the check resolves the scopes the later
    test and run gates need (``test-compile``), and a coordinate the acquisition PROVED absent is reported in Kriya's own words as a failure of the POM the
    conversation's candidate wrote (``descriptors``, _changed_build_descriptors). A check that could not resolve them for another reason is never reported as
    success."""
    if target_test:
        result = validator.run_tests(target_test=target_test)
        output = result.get("output", "")
        return f"SUCCESS: {output}" if result.get("success") else f"FAILURE: {output}"
    descriptors = list(descriptors)
    # ADAPTIVE-DEPENDENCY-API-001: every in-conversation check also rebuilds the class index of the classpath it resolved (inspect_class reads it).
    result = (validator.run_compile_check(files, resolve_test_scope=True, index_classpath=True) if descriptors
              else validator.run_compile_check(files, index_classpath=True))
    output = result.get("output", "")
    if result.get("success"):
        return f"SUCCESS: {output}"
    absence = result.get("dependency_absence")
    if descriptors and isinstance(absence, dict) and absence.get("verdict") == ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES:
        return "FAILURE: " + dependency_absence_message(absence, descriptors, absence.get("approved_hosts") or ())
    if descriptors and result.get("environment_reason_code"):
        return (f"FAILURE: NOT CONFIRMED - you changed {', '.join(descriptors)}, so this check also resolves the dependencies the tests and the application "
                f"need; that resolution returned no verdict ({result['environment_reason_code']}). This is not a verdict on your code, but the build is not "
                f"confirmed either.\n{output}")
    note = _classpath_note(validator, output, worktree_path)
    return f"FAILURE: {output}" + (f"\n\n{note}" if note else "")


def _check_list(files_in_scope: List[str], check_files: Optional[List[str]], modified_files: Dict[str, str]) -> List[str]:
    """The build check's file set: the caller's (default: the readable files) plus every file this loop wrote that it does not name - a
    file the conversation created is judged by the check from its creation on."""
    base = list(files_in_scope if check_files is None else check_files)
    return base + sorted(set(modified_files) - set(base))


def _write_new_file(args: Dict[str, Any], worktree_path: str, validator: PolymorphicValidator, creatable: Set[str],
                    writable_files: Set[str], modified_files: Dict[str, str], read_files: Set[str], observed_revisions: Dict[str, str],
                    authorized_semantic_regions: Sequence[AuthorizedSemanticRegion], strict_existing_java_files: bool,
                    baseline_contents: Optional[Dict[str, str]], validation_tool_name: str,
                    refused_operations: List[Dict[str, str]]) -> str:
    """ADAPTIVE-DEVELOPER-002: create one file the validated plan has this unit create, through AuthorizedFileWriter, bound to the
    revision it had when the conversation last saw it (absent, or this conversation's own last write). Anything else is refused and
    nothing is written: an existing file is patched, never replaced; a path the plan does not create is not created."""
    from kriya.policy.execution import PolicyDecision

    filepath, content = args.get("filepath"), args.get("content")
    if not isinstance(filepath, str) or not filepath:
        return "ERROR: write_file requires 'filepath'."
    if not isinstance(content, str):
        return "ERROR: write_file requires 'content' as one string holding the file's complete content."
    if filepath not in creatable:
        if filepath in writable_files:
            return (f"ERROR: '{filepath}' is an existing file; edit it with apply_patch. write_file creates only: {sorted(creatable)}")
        refused_operations.append({"tool": "write_file", "path": filepath, "reason_code": "NOT_A_PLANNED_CREATE"})
        return (f"REFUSED: '{filepath}' is not a file the approved plan has this unit create, so nothing was written. Files you may "
                f"create: {sorted(creatable)}. Work within the plan's files.")
    full_path = os.path.join(worktree_path, filepath)
    if os.path.lexists(full_path) and filepath not in modified_files:
        refused_operations.append({"tool": "write_file", "path": filepath, "reason_code": "CREATED_BEHIND_THE_CONVERSATION"})
        return f"ERROR: '{filepath}' appeared on disk without this conversation writing it; it is not overwritten."
    expected_revision = observed_revisions.get(filepath) or file_raw_digest(full_path)   # absent: the digest of no bytes
    if baseline_contents is not None:
        violations = find_unauthorized_semantic_changes(
            {filepath: baseline_contents.get(filepath, "")}, {filepath: content}, authorized_semantic_regions,
            strict_existing_java_files=strict_existing_java_files,
        )
        if violations:
            detail = "; ".join(f"{v.reason_code}: {v.detail}" for v in violations)
            return f"ERROR: write_file to '{filepath}' rejected - outside authorized semantic scope: {detail}"
    writer = AuthorizedFileWriter(worktree_path)
    decision = writer.authorize(full_path)
    if decision.decision is not PolicyDecision.ALLOW:
        refused_operations.append({"tool": "write_file", "path": filepath, "reason_code": str(decision.reason_code or "WRITE_DENIED")})
        return f"ERROR: writing '{filepath}' is denied: {decision.explanation}"
    os.makedirs(os.path.dirname(full_path) or worktree_path, exist_ok=True)
    try:
        new_revision = writer.commit_file(full_path, content, expected_revision=expected_revision)
    except FileRevisionConflict as revision_ex:
        return f"ERROR: {revision_ex}"
    except PolicyDeniedError as denial:
        refused_operations.append({"tool": "write_file", "path": filepath, "reason_code": "WRITE_DENIED"})
        return f"ERROR: {denial}"
    modified_files[filepath] = content
    observed_revisions[filepath] = new_revision
    read_files.add(filepath)
    if getattr(validator, "tree_binding", None) is not None:
        validator.tree_binding.authorize(filepath)  # Kriya's own authorized write
    return f"File '{filepath}' written ({len(content.encode('utf-8'))} bytes). Call {validation_tool_name} to check it."


def _written_revisions(modified_files: Dict[str, str], observed_revisions: Dict[str, str]) -> Dict[str, str]:
    """The writer's revision of every file this loop wrote (``observed_revisions`` holds it from the write on)."""
    return {path: observed_revisions[path] for path in sorted(modified_files)}


async def run_self_correction_loop(
    llm: LLMClient,
    worktree_path: str,
    validator: PolymorphicValidator,
    files_in_scope: List[str],
    compile_error_output: str,
    active_code_context: str,
    writable_files: Optional[List[str]] = None,
    max_turns: int = 4,
    model_override: Optional[str] = None,
    base_url_override: Optional[str] = None,
    api_key_override: Optional[str] = None,
    extra_body_override: Optional[Dict[str, Any]] = None,
    failure_type: str = "compile",
    target_test: Optional[str] = None,
    authorized_semantic_regions: Sequence[AuthorizedSemanticRegion] = (),
    strict_existing_java_files: bool = False,
    baseline_contents: Optional[Dict[str, str]] = None,
    request_capacity: Optional[Any] = None,
    *,
    purpose: str = PURPOSE_REPAIR,
    deadline: Optional[float] = None,
    check_files: Optional[List[str]] = None,
    creatable_files: Optional[List[str]] = None,
    extra_tools: Sequence[Dict[str, Any]] = (),
    tool_handlers: Optional[Mapping[str, Callable[[Dict[str, Any], Dict[str, str]], Awaitable[str]]]] = None,
) -> SelfCorrectionResult:
    """Runs up to max_turns of native tool-calling against the given llm,
    trying to fix a real failure using small-argument tools: the original 4
    (read_file/list_files/apply_patch/recompile-or-retest) plus, since
    2026-08-22, read-only "ground truth" tools (list_dependencies,
    inspect_class, resolve_missing_dependency; list_compiled_output was
    removed 2026-12-14, see the module docstring) that close a structural
    gap none of the original 4 could reach: an external dependency's real
    API shape - see each tool's own description for why. Returns resolved=True the moment a
    recompile()/retest() call reports SUCCESS; returns resolved=False if the
    budget runs out or the model stops calling tools without ever getting a
    passing check - either way, the caller (kriya/workflow/attempt.py) treats
    this exactly the same as if the loop had never run, falling through to
    the existing QualityGateFailure path.

    failure_type widens what "the failure" means beyond a plain compile
    error: "run_verification" is for the class of bug found live 2026-08-22
    (ignite_qpid_protocol) - a compile gate that reported success while
    build-layout was actually broken (Maven's sourceDirectory not covering
    real source files), only surfacing downstream as a confusing runtime
    "Could not find or load main class". For this failure_type, the
    validation tool is still `recompile` (unchanged - PolymorphicValidator's
    own false-positive safety net, added the same day, means a real compile
    now honestly reflects whether anything actually got built), NOT a full
    re-run of the generated application - actual runtime BEHAVIOR
    correctness stays owned by attempt.py's own run-verification cycle on
    the next attempt, this loop only fixes the INFRASTRUCTURE-shaped cause
    (wrong classpath, missing class, wrong sourceDirectory) that made the
    run fail for a reason that was never really about application logic.

    ``request_capacity`` (DEVELOPER-AUX-LOOP-PROMPT-FIT-001: the
    RequestCapacity of the binding the loop calls): no request is sent whose
    conversation no longer fits it; the loop ends there (resolved=False,
    incident "request_full") - the same "as if it never ran" contract as any
    other early end, never a request the dispatch check must refuse.

    ``purpose`` (ADAPTIVE-DEVELOPER-001): PURPOSE_REPAIR (default, every pre-existing caller, behaviour unchanged) or
    PURPOSE_DEVELOP, where ``compile_error_output`` carries the unit's TASK, a passing check mid-conversation does not end the
    loop, and a reply without tool calls is a completion REQUEST: the loop answers it with a real check of the current bytes
    (reusing the last passing check only if nothing was written since), resolves only on SUCCESS, and otherwise returns the
    check's real output to the same conversation. Every other end of a develop conversation (its turn budget, a full request, a
    model error) is concluded the same way (ADAPTIVE-COMPLETION-001, live run 20261214T201414-362d9aff): the verified state of the
    final bytes decides, never the model's wording - the check this conversation already ran on exactly these bytes, else one
    real check when the run's deadline still allows it. A check that raises (a refused or unavailable contained build)
    propagates; it never becomes success. Resolved here means only "the conversation's bytes passed its build check": the
    unit's gates, terminal gates and final approval judge the candidate after it. ``check_files``: the file set the build check judges (the unit's gate set;
    default ``files_in_scope``). ``deadline`` (time.monotonic() value, the run's generation deadline): no turn
    starts after it.

    ADAPTIVE-DEVELOPER-002 (PURPOSE_DEVELOP only): ``creatable_files`` - the files the validated plan has the unit create (offered
    ``write_file``; once created they are writable and judged by every later check); ``retest`` (the validator's contained test gate) is
    offered; ``extra_tools``/``tool_handlers`` - further tools answered by an existing owner outside this module (the investigation
    dispatcher's search verbs, the runtime-verification gate's ``run_app``): a handler gets the call's arguments and the
    conversation's writes so far (path -> revision); its string is the tool result, and an exception it raises propagates like a refused
    build check (never success)."""
    if purpose not in (PURPOSE_REPAIR, PURPOSE_DEVELOP):
        raise ValueError(f"unknown self-correction purpose {purpose!r}")
    developing = purpose == PURPOSE_DEVELOP
    validation_tool_name = "retest" if target_test else "recompile"
    writable_file_set = set(files_in_scope if writable_files is None else writable_files)
    creatable = sorted(creatable_files or ()) if developing else []
    writable_file_set |= set(creatable)          # a file the conversation created may be patched or rewritten by it afterwards
    handlers: Dict[str, Callable[[Dict[str, Any], Dict[str, str]], Awaitable[str]]] = dict(tool_handlers or {}) if developing else {}
    retest_offered = developing and not target_test
    refused_operations: List[Dict[str, str]] = []
    if target_test:
        failure_label = "targeted test failure"
    elif failure_type == "run_verification":
        failure_label = "runtime verification failure (likely a build-layout or classpath problem, not application logic)"
    else:
        failure_label = "compile failure"
    # ADAPTIVE-DEPENDENCY-CLOSURE-001 (MEASURED, run 301fb574: six turns spent on a lookup the egress policy always refuses): the external dependency
    # lookup is offered only when the egress authority allows it.
    lookup_offered = bool(getattr(validator, "dependency_lookup_allowed", False))
    # ADAPTIVE-DEPENDENCY-API-001: a class index answers only from THIS conversation's own build checks (an earlier unit's index is never reused).
    reset_index = getattr(validator, "reset_dependency_class_index", None)
    if callable(reset_index):
        reset_index()
    tools = [
        READ_FILE_TOOL, LIST_FILES_TOOL, APPLY_PATCH_TOOL,
        LIST_DEPENDENCIES_TOOL, INSPECT_CLASS_TOOL, *([RESOLVE_MISSING_DEPENDENCY_TOOL] if lookup_offered else []),
        _validation_tool(
            validation_tool_name,
            "Re-run only the failing targeted test after a patch."
            if target_test else "Re-run the project's compile check after a patch.",
        ),
    ]
    if developing:
        if creatable:
            tools.append(WRITE_FILE_TOOL)
        if retest_offered:
            tools.append(RETEST_TOOL)
        tools.extend(tool for tool in extra_tools if tool["function"]["name"] in handlers)
    offered = {tool["function"]["name"] for tool in tools}
    modified_files: Dict[str, str] = {}
    read_files: Set[str] = set()
    observed_revisions: Dict[str, str] = {}
    scope_conflict_files: Set[str] = set()
    # The revision each writable file had when the loop started (a write refuses a file changed behind the loop); a develop
    # conversation reads a whole repository, so only the files it may write are observed up front.
    for filepath in (sorted(writable_file_set) if developing else files_in_scope):
        full_path = os.path.join(worktree_path, filepath)
        if os.path.exists(full_path):
            observed_revisions[filepath] = file_raw_digest(full_path)
    transcript: List[Dict[str, Any]] = []
    last_compile_output = compile_error_output

    if developing:
        readable = sorted(files_in_scope)
        shown = ", ".join(readable) if len(readable) <= _LIST_FILES_SHOWN else (
            ", ".join(readable[:_LIST_FILES_SHOWN]) + f", ... and {len(readable) - _LIST_FILES_SHOWN} more (use list_files)")
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": _develop_system_prompt(validation_tool_name, offered)},
            {
                "role": "user",
                "content": (
                    f"Task:\n{compile_error_output}\n\n"
                    f"Files you may edit: {', '.join(sorted(writable_file_set - set(creatable))) or '(none)'}\n"
                    + (f"Files you may create (write_file): {', '.join(creatable)}\n" if creatable else "")
                    + f"Files you may read: {shown}\n\n"
                    f"Start by finding out what the task needs; call {validation_tool_name} to see what the build check "
                    "reports, and again after your changes."
                ),
            },
        ]
    else:
        messages = [
            {"role": "system", "content": _repair_system_prompt(failure_label, validation_tool_name, lookup_offered)},
            {
                "role": "user",
                "content": (
                    f"The project has this {failure_label}:\n{compile_error_output}\n\n"
                    f"Files currently in the sandbox: {', '.join(sorted(files_in_scope))}\n\n"
                    "Use the available tools to diagnose and fix the failure. Call "
                    f"{validation_tool_name} after applying a fix to check whether it worked. If it "
                    "now succeeds, stop calling tools - just reply with a short "
                    "confirmation in plain text."
                ),
            },
        ]
    # PURPOSE_DEVELOP: the modified_files state the last check judged, and its output (None: no check yet in THIS conversation; a
    # check of an earlier conversation or attempt is never reused).
    checked_covers: Optional[Dict[str, str]] = None
    checked_output = ""

    def _validate() -> str:
        return _build_check(validator, _check_list(files_in_scope, check_files, modified_files), target_test=target_test,
                            descriptors=_changed_build_descriptors(worktree_path, validator, writable_file_set, modified_files), worktree_path=worktree_path)

    def _ended(resolved: bool, final_output: str, incident: Optional[Dict[str, str]] = None) -> SelfCorrectionResult:
        return SelfCorrectionResult(
            resolved=resolved, turns_used=turns_used, final_compile_output=final_output,
            modified_files=modified_files, written_revisions=_written_revisions(modified_files, observed_revisions),
            transcript=transcript, incidents=[incident] if incident else [], refused_operations=refused_operations,
        )

    def _conclude_develop(incident: Dict[str, str]) -> SelfCorrectionResult:
        """ADAPTIVE-COMPLETION-001: a develop conversation ends without a completion request; its final bytes' verified state decides."""
        if checked_covers is not None and checked_covers == modified_files:
            check = checked_output                       # this conversation's own check of exactly these bytes: no extra check
        elif deadline is not None and time.monotonic() >= deadline:
            return _ended(False, last_compile_output, {"source": "self_correction", "type": INCIDENT_RUN_DEADLINE,
                                                        "message": "the run's generation deadline passed before the final bytes could be checked"})
        else:
            check = _validate()                          # raises on a refused/unavailable build: never success
            transcript.append({"turn": turns_used, "tool": f"{validation_tool_name} (final check)", "arguments": {}, "result": check})
        passed = check.startswith("SUCCESS")
        logger.info("Adaptive Developer: the conversation ended (%s) without a completion request; the check of its final bytes %s.",
                    incident.get("type"), "passed" if passed else "failed")
        return _ended(passed, check, {**incident, "final_check": "SUCCESS" if passed else "FAILURE"})

    turns_used = 0
    break_incident: Optional[Dict[str, str]] = None   # PURPOSE_DEVELOP: why the loop broke early (concluded below, never success by itself)
    for turn in range(max_turns):
        if deadline is not None and time.monotonic() >= deadline:
            logger.info("Self-correction loop: the run's generation deadline has passed; no further turn starts.")
            return _ended(False, last_compile_output, {"source": "self_correction", "type": INCIDENT_RUN_DEADLINE,
                                                        "message": "the run's generation deadline passed before the next turn"})
        if request_capacity is not None and conversation_tokens(request_capacity, messages, tools) > request_capacity.tokens:
            logger.info("Self-correction loop: the conversation no longer fits its request; stopping (request_full).")
            if developing:
                return _conclude_develop({"source": "self_correction", "type": "request_full",
                                          "message": f"conversation exceeds the request capacity ({request_capacity.tokens} tokens)"})
            return SelfCorrectionResult(
                resolved=False, turns_used=turns_used, final_compile_output=last_compile_output,
                modified_files=modified_files, written_revisions=_written_revisions(modified_files, observed_revisions), transcript=transcript,
                incidents=[{"source": "self_correction", "type": "request_full",
                            "message": f"conversation exceeds the request capacity ({request_capacity.tokens} tokens)"}],
            )
        turns_used = turn + 1
        try:
            result = await llm.complete_with_tools(
                messages,
                tools,
                model_override=model_override,
                base_url_override=base_url_override,
                api_key_override=api_key_override,
                extra_body_override=extra_body_override,
            )
        except Exception as exc:
            # Found live, 2026-08-17 (ignite_qpid_person, run b-10l): this call
            # had NO exception handling, despite this function's own docstring
            # explicitly promising "either way, the caller treats this exactly
            # the same as if the loop had never run" - false for an exception,
            # which propagated all the way up past attempt.py's own unguarded
            # call site to workflow.py's outer `except Exception as e:`, where
            # retry_strategy.py's handle_attempt_failure() does
            # `raw_error_context = str(e)` and - since a bare HTTP/SDK
            # exception has no `.failure` attribute - falls through to a
            # generic Failure(type="general_error", message=raw_error_context).
            # Confirmed live: three consecutive HTTP 500s from Ollama while
            # parsing the model's own native tool call ("XML syntax error on
            # line 15: element <parameter> closed by </function>") completely
            # REPLACED the real, already-captured Maven compile error
            # (compile_error_output, sitting unused in attempt.py's own local
            # scope) as the attempt's failure text - every subsequent retry
            # then implicated applicationContext.xml (the only file-like token
            # in the HTTP error text) instead of the actually-broken
            # App.java, burning the whole retry budget on a file that was
            # never broken. Degrading to resolved=False here restores the
            # documented contract: the caller (attempt.py) falls through to
            # its own _build_quality_gate_failure() call using compile_res
            # ['output'] - the real Maven error - exactly as if this optional
            # loop had never run at all.
            logger.warning(
                "Self-correction tool loop failed (optional micro-loop, not the "
                f"original compile failure) - preserving original compile error: {exc}"
            )
            if developing:
                break_incident = {"source": "self_correction", "type": "model_or_tool_error", "message": str(exc)}
                break
            return SelfCorrectionResult(
                resolved=False,
                turns_used=turns_used,
                final_compile_output=last_compile_output,
                modified_files=modified_files, written_revisions=_written_revisions(modified_files, observed_revisions),
                transcript=transcript,
                incidents=[{
                    "source": "self_correction",
                    "type": "model_or_tool_error",
                    "message": str(exc),
                }],
            )
        tool_calls = result["tool_calls"]
        if not tool_calls and developing:
            # A completion REQUEST: answered by a real check of the current bytes, never by the model's words.
            transcript.append({"turn": turn, "tool": "(completion request)", "arguments": {}, "result": result["content"] or ""})
            if checked_covers is not None and checked_covers == modified_files and checked_output.startswith("SUCCESS"):
                logger.info("Adaptive Developer: completion requested; the last passing check covers the current bytes.")
                return _ended(True, checked_output)
            check = _validate()
            last_compile_output = check
            checked_covers, checked_output = dict(modified_files), check
            transcript.append({"turn": turn, "tool": f"{validation_tool_name} (completion check)", "arguments": {}, "result": check})
            if check.startswith("SUCCESS"):
                logger.info("Adaptive Developer: completion requested and the check of the current bytes passed.")
                return _ended(True, check)
            logger.info("Adaptive Developer: completion requested but the check failed; the result goes back to the conversation.")
            messages.append({"role": "assistant", "content": result["content"] or ""})
            messages.append({"role": "user", "content": (
                f"Kriya ran {validation_tool_name} for your completion request. The task is not done:\n{check}\n\n"
                "Continue: find the cause, fix it and check again.")})
            continue
        if not tool_calls:
            # Model gave up (or thinks it's done) without a passing recompile -
            # budget effectively exhausted early, not a success.
            logger.info("Self-correction loop: model stopped calling tools without a passing recompile.")
            break

        messages.append(
            {
                "role": "assistant",
                "content": result["content"],
                "tool_calls": _to_openai_tool_call_dicts(tool_calls),
            }
        )

        for call in tool_calls:
            handler = handlers.get(call["name"])
            if handler is not None and not call.get("argument_error"):
                # The handler sees the conversation's writes so far (path -> the writer's revision): run_app binds them into the candidate first.
                tool_result_text = await handler(call["arguments"] if isinstance(call["arguments"], dict) else {},
                                                 _written_revisions(modified_files, observed_revisions))
            else:
                tool_result_text = _dispatch_tool_call(
                    call, worktree_path, validator, files_in_scope, writable_file_set,
                    active_code_context, modified_files, read_files, observed_revisions,
                    scope_conflict_files,
                    validation_tool_name=validation_tool_name, target_test=target_test,
                    authorized_semantic_regions=authorized_semantic_regions,
                    strict_existing_java_files=strict_existing_java_files,
                    baseline_contents=baseline_contents, check_files=check_files,
                    creatable_files=creatable, refused_operations=refused_operations, retest_offered=retest_offered,
                )
            transcript.append(
                {"turn": turn, "tool": call["name"], "arguments": call["arguments"], "result": tool_result_text}
            )
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_result_text})

            if scope_conflict_files:
                return SelfCorrectionResult(
                    resolved=False,
                    turns_used=turns_used,
                    final_compile_output=last_compile_output,
                    modified_files=modified_files, written_revisions=_written_revisions(modified_files, observed_revisions),
                    transcript=transcript,
                    scope_conflict_files=sorted(scope_conflict_files), refused_operations=refused_operations,
                )

            if call["name"] == validation_tool_name and developing:
                last_compile_output = tool_result_text
                checked_covers, checked_output = dict(modified_files), tool_result_text
            elif call["name"] == validation_tool_name:
                last_compile_output = tool_result_text
                if tool_result_text.startswith("SUCCESS"):
                    return SelfCorrectionResult(
                        resolved=True,
                        turns_used=turns_used,
                        final_compile_output=tool_result_text,
                        modified_files=modified_files, written_revisions=_written_revisions(modified_files, observed_revisions),
                        transcript=transcript,
                    )

    if developing:
        if break_incident is not None:
            return _conclude_develop(break_incident)
        return _conclude_develop({"source": "self_correction", "type": INCIDENT_BUDGET_EXHAUSTED,
                                  "message": f"the conversation used its {max_turns} turn(s) without a completion request"})
    return SelfCorrectionResult(
        resolved=False,
        turns_used=turns_used,
        final_compile_output=last_compile_output,
        modified_files=modified_files, written_revisions=_written_revisions(modified_files, observed_revisions),
        transcript=transcript,
    )


# Public generic name for new callers. The compatibility name above remains
# because compile-repair call sites and external tests already import it.
run_repair_loop = run_self_correction_loop

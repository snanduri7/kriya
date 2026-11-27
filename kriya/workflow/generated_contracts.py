"""GENERATED-CONTRACT-CONTEXT-001: the build-generated supertype contract of every Java file the Developer may write.

MEASURED (release run 20261127T112356-84aecb02): the planned ``VetRestControllerV1`` implements ``VetsApi``, an interface the
OpenAPI generator writes into ``target/generated-sources`` during the build. Its ``listVets()`` is a ``default`` method that carries
the ``GET /vets`` mapping and answers 501. None of the 62 model-facing requests contained it, and both models oscillated for seven
attempts between a signature that does not override (compile error) and dropping ``@Override`` (the generated default then answered
501).

This module renders, for each writable Java target, the generated types it extends or implements, resolved from the build's own
output (kriya/core/attempt_evidence/generated_sources.py) through the target's exact imports or package: the type's declaration line and annotations,
its constants, the COMPLETE declaration (annotations, signature, default body) of every method the target declares by name, and the
signatures of the rest. Where the generator's input is grounded - an ``openapi-generator-maven-plugin`` execution in the module's
pom.xml whose ``apiPackage``/``modelPackage`` is the generated type's package and whose ``inputSpec`` is a repository file - the
specification's operations for those methods (matched by the generated ``operationId``) are shown verbatim.

The section is reference only: build output, labelled as such, never a write target. It is mandatory request text (never trimmed by
the prompt fitter; a request it cannot fit is the fitter's typed refusal), bounded by construction to the types the targets name.
Nothing here is compiler-resolved; an ambiguous resolution is reported, never guessed.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from kriya.code_intel.service import parse_text
from kriya.workflow.edit_safety import _strip_java_comments_and_strings

GENERATED_CONTRACTS_HEADER = "=== Generated Build Contracts (read-only reference; build output, NOT editable) ==="
REASON_AMBIGUOUS = "GENERATED_TYPE_AMBIGUOUS"
REASON_INCOMPLETE = "GENERATED_CONTRACT_INCOMPLETE"
_TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation"})
_OPERATION_ID_RE = re.compile(r"\boperationId\s*=\s*\"([^\"]+)\"")
_HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_OPENAPI_PLUGIN = "openapi-generator-maven-plugin"
_MAX_SPEC_BYTES = 4 * 1024 * 1024
_MAX_COMPLETE_MEMBERS = 24
_MAX_COMPLETE_CHARS = 60_000


@dataclass
class GeneratedContractSection:
    text: str = ""
    shown: List[Dict[str, object]] = field(default_factory=list)
    notes: List[Dict[str, str]] = field(default_factory=list)


def _read(root: str, relative: str) -> Optional[str]:
    path = os.path.join(root, relative)
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def _generated_index(files: Dict[str, str]) -> Dict[str, List[str]]:
    """Fully qualified name (from the path below its source root's package directories) -> generated paths. Resolved by suffix:
    a generated file ``.../a/b/T.java`` declares ``a.b.T`` when its own ``package a.b;`` says so (checked when rendered)."""
    index: Dict[str, List[str]] = {}
    for path in files:
        parts = path[:-len(".java")].split("/")
        for start in range(len(parts)):
            index.setdefault(".".join(parts[start:]), []).append(path)
    return index


def _candidate_names(written: str, imports: Sequence[str], package: str) -> List[str]:
    """The fully qualified names a supertype written as ``written`` may denote in a file with these imports and package."""
    name = written.split("<", 1)[0].strip()
    if "." in name:
        return [name]
    exact = [imp for imp in imports if not imp.endswith(".*") and imp.rsplit(".", 1)[-1] == name]
    if exact:
        return exact  # a single-type import shadows the package and on-demand imports
    names = [f"{package}.{name}" if package else name]
    names += [f"{imp[:-2]}.{name}" for imp in imports if imp.endswith(".*")]
    return names


def _member_source(text: str, symbol) -> str:
    data = text.encode("utf-8")
    return data[symbol.declaration.start_byte:symbol.declaration.end_byte].decode("utf-8", "replace")


def _type_header(text: str, symbol) -> str:
    """The type's annotations and declaration up to (not including) its body."""
    source = _member_source(text, symbol)
    brace = source.find("{")
    return (source[:brace] if brace >= 0 else source).rstrip()


def _module_of(generated_path: str) -> str:
    """The module directory a generated path belongs to (``mod/target/generated-sources/...`` -> ``mod``; root -> "")."""
    parts = generated_path.split("/")
    for index, part in enumerate(parts):
        if part in ("generated-sources", "generated") and index >= 1:
            return "/".join(parts[:index - 1])
    return ""


def _openapi_executions(root: str, module: str) -> List[Dict[str, str]]:
    pom_relative = f"{module}/pom.xml" if module else "pom.xml"
    text = _read(root, pom_relative)
    if text is None:
        return []
    try:
        project = ET.fromstring(text)
    except ET.ParseError:
        return []
    namespace = project.tag[:project.tag.index("}") + 1] if project.tag.startswith("{") else ""
    found: List[Dict[str, str]] = []
    for plugin in project.iter(f"{namespace}plugin"):
        artifact = plugin.findtext(f"{namespace}artifactId") or ""
        if artifact.strip() != _OPENAPI_PLUGIN:
            continue
        for configuration in plugin.iter(f"{namespace}configuration"):
            spec = (configuration.findtext(f"{namespace}inputSpec") or "").strip()
            if not spec:
                continue
            found.append({
                "inputSpec": spec, "pom": pom_relative,
                "apiPackage": (configuration.findtext(f"{namespace}apiPackage") or "").strip(),
                "modelPackage": (configuration.findtext(f"{namespace}modelPackage") or "").strip(),
            })
    return found


def _grounded_spec(root: str, generated_path: str, package: str) -> Optional[Tuple[str, str]]:
    """(repository-relative spec path, pom path) when exactly one generator execution grounds this generated package to a
    repository specification file; None otherwise (no execution, a package it does not generate, an unresolved property)."""
    module = _module_of(generated_path)
    grounded = []
    for execution in _openapi_executions(root, module):
        if package not in (execution["apiPackage"], execution["modelPackage"]):
            continue
        spec = execution["inputSpec"]
        for prefix in ("${project.basedir}/", "${basedir}/"):
            if spec.startswith(prefix):
                spec = spec[len(prefix):]
        if "${" in spec or os.path.isabs(spec):
            continue
        relative = os.path.normpath(os.path.join(module, spec)).replace(os.sep, "/")
        if relative.startswith(".."):
            continue
        grounded.append((relative, execution["pom"]))
    unique = sorted(set(grounded))
    return unique[0] if len(unique) == 1 else None


def _spec_operations(text: str, operation_ids: Iterable[str]) -> Dict[str, str]:
    """operationId -> the verbatim specification lines of its path key and that operation (YAML or JSON)."""
    import yaml  # local: only a grounded specification needs it

    wanted = set(operation_ids)
    if not wanted:
        return {}
    try:
        document = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return {}
    if not isinstance(document, yaml.MappingNode):
        return {}
    lines = text.splitlines()
    found: Dict[str, str] = {}
    paths = next((value for key, value in document.value if getattr(key, "value", None) == "paths"), None)
    if not isinstance(paths, yaml.MappingNode):
        return {}
    for path_key, path_item in paths.value:
        if not isinstance(path_item, yaml.MappingNode):
            continue
        for method_key, operation in path_item.value:
            if getattr(method_key, "value", None) not in _HTTP_METHODS or not isinstance(operation, yaml.MappingNode):
                continue
            operation_id = next((getattr(v, "value", None) for k, v in operation.value if getattr(k, "value", None) == "operationId"), None)
            if operation_id not in wanted or operation_id in found:
                continue
            end = operation.end_mark
            # A block node ends where the next token starts: that line belongs to the node only when text precedes the mark on it.
            end_line = end.line + 1 if end.line < len(lines) and lines[end.line][:end.column].strip() else end.line
            block = [lines[path_key.start_mark.line]]
            if method_key.start_mark.line != path_key.start_mark.line:
                block += lines[method_key.start_mark.line:end_line]
            found[operation_id] = "\n".join(line.rstrip() for line in block).rstrip()
    return found


def _has_body(owner, member) -> bool:
    """Whether the generated member carries a body: an interface's default/static/private method, a class's non-abstract method."""
    modifiers = set(member.modifiers or ())
    if owner.kind == "interface":
        return bool(modifiers & {"default", "static", "private"})
    return "abstract" not in modifiers and "native" not in modifiers


def _calls(source: str, names: Iterable[str]) -> List[str]:
    """The member names ``source`` invokes (``name(``, ``this.name(``, ``Type.super.name(``), comments and literals excluded."""
    code = _strip_java_comments_and_strings(source)
    return sorted(n for n in names if re.search(r"(?<![\w$])" + re.escape(n) + r"\s*\(", code))


def _complete_members(text: str, by_name: Dict[str, List], start: Sequence, target_text: str,
                      target_declared: Iterable[str]) -> Tuple[List, Dict[int, str], List[str]]:
    """GENERATED-CONTRACT-SEMANTICS-001: the members shown with their complete declaration - ``start`` (what the target implements
    and the task names), every member the target's CURRENT text calls (on a retry or repair, the candidate's own calls), and,
    transitively, every member of the same type a shown body calls. Bounded (count and characters) with cycle protection; what the
    bound leaves out is returned, never dropped silently. A member the target itself declares is not "called" by its declaration."""
    complete: List = []
    reasons: Dict[int, str] = {}
    omitted: List[str] = []
    seen: set = set()
    size = 0
    queue: List[Tuple[object, str]] = [(m, "") for m in start]
    declared = set(target_declared)
    for name in _calls(target_text, [n for n in by_name if n not in declared]):
        queue.extend((m, " (called by your file's current code)") for m in by_name[name])
    while queue:
        member, reason = queue.pop(0)
        if id(member) in seen:
            continue
        seen.add(id(member))
        source = _member_source(text, member)
        if len(complete) >= _MAX_COMPLETE_MEMBERS or size + len(source) > _MAX_COMPLETE_CHARS:
            omitted.append(member.name)
            continue
        complete.append(member)
        reasons[id(member)] = reason
        size += len(source)
        for name in _calls(source, [n for n in by_name if n != member.name]):
            queue.extend((callee, f" (called by {member.name})") for callee in by_name[name])
    return complete, reasons, sorted(set(omitted))


def _render_type(worktree: str, snapshot, target: str, relation: str, generated_path: str, notes: List[Dict[str, str]],
                 target_methods: Sequence[str], focus_text: str, target_text: str = "") -> Optional[Tuple[str, Dict[str, object]]]:
    text = snapshot.files[generated_path]
    structure = parse_text(generated_path, text)
    types = [s for s in structure.symbols if s.kind in _TYPE_KINDS and s.parent_id is None]
    if structure.state.value != "PARSED" or len(types) != 1:
        notes.append({"reason_code": REASON_INCOMPLETE, "target": target, "generated": generated_path,
                      "detail": f"the generated file did not parse completely ({structure.state.value}, {len(types)} top-level types)"})
        return None
    owner = types[0]
    members = [s for s in structure.symbols if s.parent_id == owner.symbol_id]
    callables = [m for m in members if m.is_callable]
    by_name: Dict[str, List] = {}
    for member in callables:
        by_name.setdefault(member.name, []).append(member)
    declared = set(target_methods)
    implemented = [m for m in callables if m.name in declared]
    # Bounded to what the task is about: the methods it names get their complete declaration; when it names none of them, all do.
    named = [m for m in implemented if re.search(r"(?<![\w$])" + re.escape(m.name) + r"(?![\w$])", focus_text or "")]
    overridden = named or implemented
    complete, reasons, omitted = _complete_members(text, by_name, overridden, target_text, declared)
    others = [m for m in callables if m not in complete]
    constants = [m for m in members if m.kind == "field"]
    lines = [
        f"--- Generated type {owner.lookup_key} ---",
        f"Generated file (build output, not a repository file; you cannot edit it): {generated_path}",
        f"Captured from the build of the '{snapshot.gate}' gate.",
        f"Your file {target} {relation} it." if relation else "Shown on request (a tool lookup of this type).",
        _type_header(text, owner),
    ]
    if constants:
        lines.append("  // constants")
        lines.extend("  " + _member_source(text, c).strip() for c in constants)
    for member in complete:
        lines.append(f"  // {member.name}: complete generated declaration{reasons[id(member)]}")
        if member in implemented and "default" in member.modifiers:
            lines.append(f"  // NOTE: a default method. Unless {os.path.basename(target)} declares {member.name} with exactly this parameter "
                         "list, Java does not treat it as an override, the method above stays the implementation and its default body "
                         "below runs.")
        lines.append(_member_source(text, member))
    if others:
        lines.append("  // other members (exact signatures; neither the task nor any code shown here calls them)")
        for member in others:
            if _has_body(owner, member):
                lines.append(f"  {member.signature_text} {{ ... }}  // has a generated body, not shown")
            else:
                lines.append(f"  {member.signature_text};")
    if omitted:
        notes.append({"reason_code": REASON_INCOMPLETE, "target": target, "generated": generated_path,
                      "detail": "the complete declarations of " + ", ".join(sorted(omitted)) + " are called by the code shown but exceed "
                                f"the bound of {_MAX_COMPLETE_MEMBERS} members / {_MAX_COMPLETE_CHARS} characters"})
    lines.append("}")
    operation_ids = [match.group(1) for m in overridden for match in [_OPERATION_ID_RE.search(_member_source(text, m))] if match]
    detail: Dict[str, object] = {"target": target, "generated": generated_path, "type": owner.lookup_key,
                                 "methods": [m.name for m in overridden], "complete": [m.name for m in complete],
                                 "omitted": sorted(omitted), "spec": None}
    if operation_ids:
        grounded = _grounded_spec(worktree, generated_path, structure.namespace)
        spec_text = _read(worktree, grounded[0]) if grounded is not None else None
        if grounded is not None and spec_text is not None and len(spec_text.encode("utf-8")) <= _MAX_SPEC_BYTES:
            operations = _spec_operations(spec_text, operation_ids)
            if operations:
                lines.append(f"Originating specification {grounded[0]} (input of {_OPENAPI_PLUGIN} in {grounded[1]}), "
                             "the operations of the methods above, verbatim:")
                lines.extend(operations[op] for op in operation_ids if op in operations)
                detail["spec"] = grounded[0]
                detail["operations"] = [op for op in operation_ids if op in operations]
        if detail["spec"] is None:
            lines.append("(No originating specification is shown: the generator's input could not be grounded to a repository file.)")
    return "\n".join(lines), detail


def render_generated_contracts(worktree: str, targets: Iterable[str], snapshot, focus_text: str = "") -> GeneratedContractSection:
    """The section for these writable targets (empty when none implements or extends a captured generated type). ``focus_text``: the
    task's own text (goal, strategy, acceptance criteria); a generated method it names is shown complete, with its operation."""
    section = GeneratedContractSection()
    if snapshot is None or not snapshot.files:
        return section
    index = _generated_index(snapshot.files)
    blocks: List[str] = []
    rendered: set = set()
    for target in sorted({t for t in targets if t.endswith(".java")}):
        text = _read(worktree, target)
        if text is None:
            continue
        structure = parse_text(target, text)
        for declared in (s for s in structure.symbols if s.kind in _TYPE_KINDS):
            methods = [m.name for m in structure.symbols if m.parent_id == declared.symbol_id and m.is_callable]
            for relation, written_names in (("extends", declared.extends), ("implements", declared.implements)):
                for written in written_names:
                    candidates = [(name, path) for name in _candidate_names(written, structure.imports, structure.namespace)
                                  for path in index.get(name, ())]
                    if not candidates:
                        continue  # a repository or library type: shown, if at all, by the ordinary context
                    if len({path for _name, path in candidates}) != 1:
                        section.notes.append({"reason_code": REASON_AMBIGUOUS, "target": target, "written": written,
                                              "detail": "several generated files match: " + ", ".join(sorted({p for _n, p in candidates}))})
                        continue
                    name, path = candidates[0]
                    if parse_text(path, snapshot.files[path]).namespace + "." + name.rsplit(".", 1)[-1] != name:
                        continue  # the file's own package says it is another type
                    key = (target, path)
                    if key in rendered:
                        continue
                    rendered.add(key)
                    result = _render_type(worktree, snapshot, target, relation, path, section.notes, methods, focus_text, text)
                    if result is not None:
                        blocks.append(result[0])
                        section.shown.append(result[1])
    if snapshot.truncated:
        section.notes.append({"reason_code": REASON_INCOMPLETE, "target": "*", "detail": "the build produced more generated sources than "
                              "are kept; a generated type not shown here may exist"})
    if blocks or section.notes:
        note_lines = [f"(Not shown: {n.get('written') or n.get('generated') or n['target']}: {n['detail']} [{n['reason_code']}])"
                      for n in section.notes]
        section.text = (
            f"\n\n{GENERATED_CONTRACTS_HEADER}\n"
            "These declarations are produced by the build from the repository's generator inputs. They are not files you may "
            "write: implement against them in the files you are allowed to change.\n\n"
            + "\n\n".join(blocks + note_lines) + "\n"
        )
    return section


def generated_type_path(snapshot, fully_qualified_name: str) -> Optional[str]:
    """SELF-CORRECTION-GENERATED-REACH-001: the captured generated file that declares exactly ``fully_qualified_name`` (its path names the
    type and its own package says so), or None. Several candidates -> None (never a guess)."""
    files = getattr(snapshot, "files", None) or {}
    if not files or "." not in fully_qualified_name:
        return None
    candidates = _generated_index(files).get(fully_qualified_name, [])
    exact = [path for path in candidates
             if parse_text(path, files[path]).namespace + "." + fully_qualified_name.rsplit(".", 1)[-1] == fully_qualified_name]
    return exact[0] if len(exact) == 1 else None


def render_generated_type(worktree: str, snapshot, generated_path: str, *, target: str = "", target_text: str = "",
                          target_methods: Sequence[str] = (), focus_text: str = "") -> Optional[str]:
    """One captured generated type through the same rendering the Developer's contract section uses (header, constants, complete
    declarations of the focused implemented methods and of every same-type member they or ``target_text`` call, exact signatures of the
    rest, grounded spec operations), for a tool lookup. None when the file does not parse completely (the caller reports it)."""
    notes: List[Dict[str, str]] = []
    result = _render_type(worktree, snapshot, target, "", generated_path, notes, list(target_methods), focus_text, target_text)
    if result is None:
        return None
    note_lines = [f"(Not shown: {n['detail']} [{n['reason_code']}])" for n in notes]
    return "\n".join([result[0]] + note_lines)

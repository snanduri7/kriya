"""ADAPTIVE-DEPENDENCY-API-001 (live run 20261217T174424-80297255, s8): the class names on a Maven build's RESOLVED classpath, so the adaptive Developer can
find a dependency class by its simple name instead of guessing packages (s8 guessed ``org.apache.qpid.broker.SystemLauncher`` thirteen ways; the class is
``org.apache.qpid.server.SystemLauncher`` in qpid-broker-core-9.2.1, which the build had resolved).

Source of truth: Maven's own ``dependency:list`` of the build that ran (``MAVEN_DEPENDENCY_LIST_GOALS``, executed inside the adaptive check's contained
invocation, never on the host), read after the build from the build view; the jars are the files that listing names in the scope's ephemeral layer. A
jar is only READ as a ZIP directory (entry names): nothing from it is executed, loaded or decompressed. The index is evidence produced by a build of the
candidate's POM (which also chooses its plugins): it informs the model and never decides anything."""
from __future__ import annotations

import hashlib
import os
import re
import zipfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from kriya.config.environment import KRIYA_DIRECTORY_NAME
from kriya.platform.filesystem_semantics import PathIdentity, PathRelation, path_identity, path_relation
from kriya.tools.containment_oci import CONTAINER_WORKSPACE_MOUNT

# Pinned (an unpinned ``dependency:list`` resolves the plugin version from registry metadata, which the offline attempt cannot read). MEASURED
# 2026-12-17 in the contained compile of run 80297255's s8 and of run 301fb574's s1 POM: the compiler errors and the absence verdict are unchanged by it.
MAVEN_DEPENDENCY_LIST_PLUGIN = "org.apache.maven.plugins:maven-dependency-plugin:3.8.1"
MAVEN_DEPENDENCY_LIST_FILE = "kriya-dependency-list.txt"
MAVEN_DEPENDENCY_LIST_GOALS = (f"{MAVEN_DEPENDENCY_LIST_PLUGIN}:list", f"-DoutputFile=target/{MAVEN_DEPENDENCY_LIST_FILE}",
                               "-DoutputAbsoluteArtifactFilename=true", "-DincludeScope=test")

MAX_ARTIFACTS = 2000
MAX_JAR_BYTES = 256 * 1024 * 1024
MAX_ENTRIES_PER_JAR = 200_000
MAX_CLASSES = 1_000_000
MAX_LISTING_BYTES = 4 * 1024 * 1024
MAX_MATCHES_SHOWN = 10

# ``   g:a:type[:classifier]:version:scope:/abs/path.jar -- module name [auto]`` (maven-dependency-plugin 3.8.1, MEASURED)
_LISTING_LINE_RE = re.compile(r"^\s*(?P<coords>[^\s/]+):(?P<path>/\S+)(?:\s+--\s+module\s+.*)?\s*$")
_SCOPES = frozenset({"compile", "provided", "runtime", "test", "system", "import"})
_CLASS_ENTRY_RE = re.compile(r"^(?:[A-Za-z_$][\w$]*/)*[A-Za-z_$][\w$]*\.class$")


@dataclass(frozen=True)
class ListedArtifact:
    gav: str                # group:artifact:version (classifier appended when present)
    scope: str
    container_path: str


@dataclass
class ClassIndex:
    """One build's resolved classpath, by class. ``identity`` digests the listing's artifacts with each jar's bytes; ``bound_descriptors`` are the
    candidate's build-descriptor digests the build ran on (a lookup is answered only while they are unchanged)."""
    identity: str
    bound_descriptors: Dict[str, str]
    artifacts: Tuple[ListedArtifact, ...]
    classes: Dict[str, Tuple[str, str]] = field(default_factory=dict)          # fqcn -> (gav, scope)
    by_simple: Dict[str, List[str]] = field(default_factory=dict)              # simple name -> [fqcn]
    incomplete: List[str] = field(default_factory=list)                         # why the index may lack a class (absence then unproven)

    def lookup(self, simple_name: str) -> List[Tuple[str, str, str]]:
        return [(fqcn, *self.classes[fqcn]) for fqcn in sorted(self.by_simple.get(simple_name, ()))]


def parse_maven_dependency_list(text: str) -> Tuple[List[ListedArtifact], List[str]]:
    """The artifacts of a ``dependency:list`` output file, and the lines that could not be read (never guessed)."""
    artifacts: List[ListedArtifact] = []
    unread: List[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.strip().startswith("The following files have been resolved") or line.strip() == "none":
            continue
        match = _LISTING_LINE_RE.match(line)
        parts = match.group("coords").split(":") if match else []
        if len(parts) not in (5, 6) or parts[-1] not in _SCOPES:
            unread.append(line.strip()[:200])
            continue
        group, artifact, _type = parts[0], parts[1], parts[2]
        classifier, version = (parts[3], parts[4]) if len(parts) == 6 else ("", parts[3])
        gav = f"{group}:{artifact}:{version}" + (f":{classifier}" if classifier else "")
        artifacts.append(ListedArtifact(gav=gav, scope=parts[-1], container_path=match.group("path")))
    return artifacts, unread


def _host_path(container_path: str, container_root: str, cache_dir: str) -> Optional[str]:
    root = container_root.rstrip("/") + "/"
    if not container_path.startswith(root):
        return None
    candidate = os.path.realpath(os.path.join(cache_dir, container_path[len(root):]))
    base = os.path.realpath(cache_dir)
    inside = path_relation(base, candidate) is PathRelation.WITHIN and path_identity(base, candidate) is not PathIdentity.SAME
    return candidate if inside else None


def build_class_index(listings: Sequence[str], *, cache_dir: str, container_root: str, bound_descriptors: Dict[str, str]) -> ClassIndex:
    """The index of the jars the listings name, read from ``cache_dir`` (the scope's layer the build used). Every bound is a recorded incompleteness,
    never an exception: a malformed, oversized or missing jar is skipped and named."""
    artifacts: Dict[Tuple[str, str], ListedArtifact] = {}
    incomplete: List[str] = []
    for text in listings:
        if len(text) > MAX_LISTING_BYTES:
            incomplete.append(f"a dependency listing over {MAX_LISTING_BYTES} bytes was not read")
            continue
        found, unread = parse_maven_dependency_list(text)
        if unread:
            incomplete.append(f"{len(unread)} listing line(s) not understood (first: {unread[0]!r})")
        for item in found:
            artifacts.setdefault((item.gav, item.container_path), item)
    ordered = sorted(artifacts.values(), key=lambda a: (a.gav, a.container_path))
    if len(ordered) > MAX_ARTIFACTS:
        incomplete.append(f"{len(ordered) - MAX_ARTIFACTS} artifact(s) beyond the first {MAX_ARTIFACTS} not indexed")
        ordered = ordered[:MAX_ARTIFACTS]
    identity = hashlib.sha256()
    classes: Dict[str, Tuple[str, str]] = {}
    for item in ordered:
        identity.update(f"{item.gav}|{item.scope}|".encode())
        if not item.container_path.endswith(".jar"):
            identity.update(b"not-a-jar\n")
            continue
        path = _host_path(item.container_path, container_root, cache_dir)
        if path is None or not os.path.isfile(path):
            incomplete.append(f"{item.gav}: its jar is not in this build's dependency layer")
            identity.update(b"missing\n")
            continue
        size = os.path.getsize(path)
        if size > MAX_JAR_BYTES:
            incomplete.append(f"{item.gav}: jar of {size} bytes over the {MAX_JAR_BYTES} limit, not read")
            identity.update(f"oversized:{size}\n".encode())
            continue
        with open(path, "rb") as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()
        identity.update(f"{digest}\n".encode())
        try:
            with zipfile.ZipFile(path) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_ENTRIES_PER_JAR:
                    incomplete.append(f"{item.gav}: {len(infos)} archive entries over the {MAX_ENTRIES_PER_JAR} limit, not read")
                    continue
                names = [info.filename for info in infos]
        except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError) as error:
            incomplete.append(f"{item.gav}: not a readable jar ({type(error).__name__})")
            continue
        for name in names:
            if (name.startswith("META-INF/") or "$" in name or not _CLASS_ENTRY_RE.match(name)
                    or name.endswith(("module-info.class", "package-info.class"))):
                continue
            fqcn = name[:-len(".class")].replace("/", ".")
            if fqcn in classes:
                continue
            if len(classes) >= MAX_CLASSES:
                incomplete.append(f"more than {MAX_CLASSES} classes: the rest not indexed")
                break
            classes[fqcn] = (item.gav, item.scope)
        else:
            continue
        break
    by_simple: Dict[str, List[str]] = {}
    for fqcn in classes:
        by_simple.setdefault(fqcn.rsplit(".", 1)[-1], []).append(fqcn)
    return ClassIndex(identity=identity.hexdigest(), bound_descriptors=dict(bound_descriptors), artifacts=tuple(ordered), classes=classes,
                      by_simple=by_simple, incomplete=incomplete)


def build_descriptor_digests(root: str) -> Dict[str, str]:
    """sha256 of every ``pom.xml`` under ``root`` (build output and VCS directories skipped): the candidate dependency state a class index is bound to."""
    digests: Dict[str, str] = {}
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in ("target", ".git", KRIYA_DIRECTORY_NAME, "node_modules"))
        if "pom.xml" in files:
            path = os.path.join(current, "pom.xml")
            try:
                with open(path, "rb") as handle:
                    digests[os.path.relpath(path, root)] = hashlib.sha256(handle.read()).hexdigest()
            except OSError:
                digests[os.path.relpath(path, root)] = "unreadable"
    return digests


def _describe(matches: Sequence[Tuple[str, str, str]]) -> str:
    shown = [f"{fqcn} ({gav}, scope {scope})" for fqcn, gav, scope in matches[:MAX_MATCHES_SHOWN]]
    more = f" and {len(matches) - MAX_MATCHES_SHOWN} more" if len(matches) > MAX_MATCHES_SHOWN else ""
    return "; ".join(shown) + more


def describe_class_lookup(index: ClassIndex, fully_qualified_name: str) -> str:
    """``inspect_class`` for a class that is not a workspace file: what THIS build's resolved classpath holds (presence and origin only)."""
    simple = fully_qualified_name.rsplit(".", 1)[-1]
    source = (f"this build's resolved dependencies ({len(index.artifacts)} artifacts, {len(index.classes)} classes, as listed by Maven in your last "
              "build check)")
    found = index.classes.get(fully_qualified_name)
    if found is not None:
        return (f"'{fully_qualified_name}' IS on {source}: {found[0]} (scope {found[1]}). Its methods are not shown here; the compiler (the build "
                "check) is the authority on how you call it.")
    matches = index.lookup(simple)
    caveat = (f" The index is INCOMPLETE ({'; '.join(index.incomplete[:3])}), so a missing class is not proven absent."
              if index.incomplete else "")
    if not matches:
        return f"'{fully_qualified_name}' is NOT on {source}, and no class named {simple} is.{caveat}"
    if len(matches) == 1:
        return f"'{fully_qualified_name}' is NOT on {source}. The one class named {simple} there is: {_describe(matches)}.{caveat}"
    return (f"'{fully_qualified_name}' is NOT on {source}. {len(matches)} classes named {simple} are there (Kriya does not choose between them): "
            f"{_describe(matches)}.{caveat}")


_MISSING_PACKAGE_RE = re.compile(r"^\[ERROR\]\s+(?P<path>\S+?\.java):\[(?P<line>\d+),(?P<col>\d+)\]\s+package (?P<package>[\w.]+) does not exist\s*$")
_CANNOT_FIND_RE = re.compile(r"^\[ERROR\]\s+(?P<path>\S+?\.java):\[(?P<line>\d+),(?P<col>\d+)\]\s+cannot find symbol\s*$")
_SYMBOL_RE = re.compile(r"^\s*symbol:\s+(?:class|variable|interface)\s+(?P<name>[A-Z][\w$]*)\s*$")
_IMPORT_RE = re.compile(r"^\s*import\s+(?P<name>[\w.]+)\s*;")


def unresolved_class_names(compiler_output: str, read_line) -> List[Tuple[str, str]]:
    """(source path, simple class name) of every class javac could not resolve: ``package X does not exist`` (the name read from the source line's
    ``import X.Name;``) and ``cannot find symbol`` of a capitalized class/variable. ``read_line(path, n)`` returns that source line or None."""
    names: List[Tuple[str, str]] = []
    lines = compiler_output.splitlines()
    for position, line in enumerate(lines):
        missing = _MISSING_PACKAGE_RE.match(line)
        if missing:
            source = read_line(missing.group("path"), int(missing.group("line"))) or ""
            imported = _IMPORT_RE.match(source)
            if imported and imported.group("name").startswith(missing.group("package") + "."):
                tail = imported.group("name")[len(missing.group("package")) + 1:]
                if tail and "." not in tail and tail[0].isupper():
                    names.append((missing.group("path"), tail))
            continue
        if _CANNOT_FIND_RE.match(line):
            for follower in lines[position + 1:position + 3]:
                symbol = _SYMBOL_RE.match(follower)
                if symbol:
                    names.append((_CANNOT_FIND_RE.match(line).group("path"), symbol.group("name")))
                    break
    seen: Dict[str, str] = {}
    for path, name in names:
        seen.setdefault(name, path)
    return [(path, name) for name, path in seen.items()]


def classpath_hint(index: ClassIndex, unresolved: Sequence[Tuple[str, str]]) -> str:
    """Kriya's note under a failed compile: for each class javac could not resolve, the classes of that simple name on the resolved classpath. Only
    what the index grounds; nothing is changed in any file."""
    notes: List[str] = []
    for path, name in list(unresolved)[:8]:
        matches = index.lookup(name)
        main_source = "/src/main/" in "/" + path.lstrip("/")
        if matches:
            visible = [m for m in matches if not (main_source and m[2] == "test")]
            hidden = len(matches) - len(visible)
            if visible:
                notes.append(f"- {name}: on this build's classpath as {_describe(visible)}"
                             + (f" ({hidden} more only in test scope, not visible to src/main)" if hidden else ""))
            else:
                notes.append(f"- {name}: only in TEST scope ({_describe(matches)}), not visible to {path.rsplit('/', 1)[-1]} under src/main")
        elif not index.incomplete:
            notes.append(f"- {name}: no class of that name is on this build's resolved classpath")
    if not notes:
        return ""
    return ("KRIYA CLASSPATH NOTE (the classes Maven resolved for this build, by simple name; information only - nothing was changed):\n"
            + "\n".join(notes))


def compile_classpath_note(index: ClassIndex, compiler_output: str, worktree_path: str) -> str:
    """``classpath_hint`` for a contained compile's output: javac names files under the container's workspace mount; their lines are read from the same
    relative path in ``worktree_path`` (never outside it)."""
    root = os.path.realpath(worktree_path)
    prefix = CONTAINER_WORKSPACE_MOUNT.rstrip("/") + "/"

    def read_line(path: str, number: int) -> Optional[str]:
        if not path.startswith(prefix):
            return None
        full = os.path.realpath(os.path.join(root, path[len(prefix):]))
        if path_relation(root, full) is not PathRelation.WITHIN or not os.path.isfile(full):   # a regular file is never the root itself
            return None
        try:
            with open(full, encoding="utf-8", errors="replace") as handle:
                for position, text in enumerate(handle, start=1):
                    if position == number:
                        return text
        except OSError:
            return None
        return None

    return classpath_hint(index, unresolved_class_names(compiler_output, read_line))

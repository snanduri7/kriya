"""SPRING-XML-CLASS-RESOLUTION-001: a Spring beans XML a unit writes names only classes and properties the build can load.

Why (MEASURED, live runs 20261213T070109-a692488f, 20261213T193543-86235690, 20261214T054429-1c95b257 - one goal, three runs, identical
bytes): unit s6 wrote ignite-config.xml with a ``<bean class="org.apache.ignite.configuration.FileSystemConfiguration">`` under a
``gridFileSystemConfiguration`` property. Neither exists in ignite-core 2.18.0. s6's gates (compile, tests) never load the XML, so it passed;
the defect surfaced two units later when s8 RAN the application, where s8 may not edit s6's file - a convergence round at best, a failed run
at worst (1c95b257).

The check runs inside the Maven compile gate, after ``mvn compile`` succeeded, inside that gate's verification scope. It reads - never
executes - the compiled output (``target/classes`` of every module) and the jars of the scope's ephemeral Maven repository (seeded from
THIS project's sealed dependency set, then used offline by the gate). A class found in neither cannot be loaded by the build; a property
with no setter on the class or any superclass cannot be set by Spring. Anything it cannot judge soundly it does not judge: JDK packages,
placeholders and SpEL, beans built by a factory, nested property paths, a class file it cannot read. It never passes anything the gates
did not pass; the application's own runtime check stays the authority."""
from __future__ import annotations

import os
import re
import struct
import zipfile
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from xml.etree import ElementTree

BEANS_NS = "http://www.springframework.org/schema/beans"
_JDK_PREFIXES = ("java.", "javax.", "jdk.", "sun.", "com.sun.", "org.w3c.", "org.xml.", "org.ietf.")
_JAVA_NAME = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+$")
_PROPERTY_NAME = re.compile(r"^[A-Za-z_$][\w$]*$")


class ClassIndex:
    """Class-file bytes by internal name (``a/b/C``), from compiled output directories and jars. Read lazily; nothing is executed."""

    def __init__(self, class_dirs: Sequence[str], jars: Sequence[str]) -> None:
        self._dirs = list(class_dirs)
        self._jar_of: Dict[str, str] = {}
        self.jar_packages: set = set()        # packages a dependency jar provides (internal form, a/b)
        for jar in jars:
            try:
                with zipfile.ZipFile(jar) as archive:
                    for name in archive.namelist():
                        if name.endswith(".class"):
                            self._jar_of.setdefault(name[:-6], jar)
                            if "/" in name:
                                self.jar_packages.add(name.rsplit("/", 1)[0])
            except (OSError, zipfile.BadZipFile):
                continue

    def __contains__(self, internal: str) -> bool:
        return internal in self._jar_of or any(os.path.isfile(os.path.join(d, internal + ".class")) for d in self._dirs)

    def from_jar(self, internal: str) -> bool:
        return internal in self._jar_of and not any(os.path.isfile(os.path.join(d, internal + ".class")) for d in self._dirs)

    def read(self, internal: str) -> Optional[bytes]:
        for directory in self._dirs:
            path = os.path.join(directory, internal + ".class")
            if os.path.isfile(path):
                try:
                    with open(path, "rb") as handle:
                        return handle.read()
                except OSError:
                    return None
        jar = self._jar_of.get(internal)
        if jar is None:
            return None
        try:
            with zipfile.ZipFile(jar) as archive:
                return archive.read(internal + ".class")
        except (OSError, KeyError, zipfile.BadZipFile):
            return None

    def resolve(self, class_name: str) -> Optional[str]:
        """The internal name Spring's class loading would find for ``class_name`` (``a.b.C`` or, for a nested class, ``a.b.C$D`` /
        ``a.b.C.D``), or None."""
        candidate = class_name.replace(".", "/")
        if candidate in self:
            return candidate
        parts = class_name.split(".")
        for split in range(len(parts) - 1, 0, -1):      # Outer.Inner -> Outer$Inner
            nested = "/".join(parts[:split]) + "$" + "$".join(parts[split:])
            if nested in self:
                return nested
        return None


def _methods_and_super(data: bytes) -> Optional[Tuple[List[Tuple[str, str]], Optional[str]]]:
    """(method (name, descriptor) list, super class internal name) of a class file, or None when it cannot be read."""
    try:
        if data[:4] != b"\xca\xfe\xba\xbe":
            return None
        count = struct.unpack_from(">H", data, 8)[0]
        offset, pool = 10, [None] * count
        index = 1
        while index < count:
            tag = data[offset]
            if tag == 1:
                length = struct.unpack_from(">H", data, offset + 1)[0]
                pool[index] = ("utf8", data[offset + 3: offset + 3 + length].decode("utf-8", "replace"))
                offset += 3 + length
            elif tag in (3, 4):
                offset += 5
            elif tag in (5, 6):
                offset += 9
                index += 1
            elif tag == 7:
                pool[index] = ("class", struct.unpack_from(">H", data, offset + 1)[0])
                offset += 3
            elif tag in (8, 16, 19, 20):
                offset += 3
            elif tag in (9, 10, 11, 12, 17, 18):
                offset += 5
            elif tag == 15:
                offset += 4
            else:
                return None
            index += 1

        def utf8(i: int) -> str:
            return pool[i][1]

        super_index = struct.unpack_from(">H", data, offset + 4)[0]
        super_name = utf8(pool[super_index][1]) if super_index else None
        interfaces = struct.unpack_from(">H", data, offset + 6)[0]
        offset += 8 + 2 * interfaces

        def skip_members(at: int, collect: Optional[List[Tuple[str, str]]]) -> int:
            members = struct.unpack_from(">H", data, at)[0]
            at += 2
            for _ in range(members):
                name_index, descriptor_index, attributes = struct.unpack_from(">HHH", data, at + 2)
                if collect is not None:
                    collect.append((utf8(name_index), utf8(descriptor_index)))
                at += 8
                for _ in range(attributes):
                    at += 6 + struct.unpack_from(">I", data, at + 2)[0]
            return at

        offset = skip_members(offset, None)
        methods: List[Tuple[str, str]] = []
        skip_members(offset, methods)
        return methods, super_name
    except (IndexError, struct.error, TypeError):
        return None


def _has_setter(index: ClassIndex, internal: str, prop: str) -> Optional[bool]:
    """True/False when the class chain was read completely; None when any class of it could not be read (no judgement)."""
    setter = "set" + prop[:1].upper() + prop[1:]
    seen = set()
    current: Optional[str] = internal
    while current and current not in seen:
        seen.add(current)
        if current == "java/lang/Object":
            return False
        data = index.read(current)
        if data is None:
            return None              # a JDK superclass or an unreadable class: not judged
        parsed = _methods_and_super(data)
        if parsed is None:
            return None
        methods, current = parsed
        if any(name == setter and _single_argument(descriptor) for name, descriptor in methods):   # Spring: any return type
            return True
    return None


def _single_argument(descriptor: str) -> bool:
    inner = descriptor[1: descriptor.index(")")]
    count, i = 0, 0
    while i < len(inner):
        while inner[i] == "[":
            i += 1
        i = inner.index(";", i) + 1 if inner[i] == "L" else i + 1
        count += 1
    return count == 1


def _line_of(text: str, needle: str) -> Optional[int]:
    position = text.find(needle)
    return text.count("\n", 0, position) + 1 if position >= 0 else None


def check_spring_xml(path: str, text: str, index: ClassIndex) -> List[str]:
    """The findings for one Spring beans XML (empty: nothing provably wrong, or not a Spring beans file)."""
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return []                    # not well-formed: other gates and the runtime check own that
    if root.tag != f"{{{BEANS_NS}}}beans":
        return []
    findings: List[str] = []
    for bean in root.iter(f"{{{BEANS_NS}}}bean"):
        class_name = (bean.get("class") or "").strip()
        if not class_name or not _JAVA_NAME.match(class_name) or class_name.startswith(_JDK_PREFIXES):
            continue
        internal = index.resolve(class_name)
        line = _line_of(text, f'"{class_name}"')
        where = f"{path}" + (f" line {line}" if line else "")
        if internal is None:
            # Judged ONLY in a package a dependency jar provides: a project class (any other package) may be written by a LATER unit of
            # the plan, and a package no jar provides may come from a dependency this scope did not fetch - neither is provable here.
            if class_name.rsplit(".", 1)[0].replace(".", "/") not in index.jar_packages:
                continue
            findings.append(f"{where}: bean class '{class_name}' is not in this build - not compiled by the project and not in any "
                            "dependency Maven resolved for it (the declared dependency versions do not contain it). Use a class those "
                            "versions provide, or remove the bean and the property that holds it.")
            continue
        if bean.get("factory-method") or bean.get("factory-bean"):
            continue                 # the bean's type is the factory's product, not ``class``
        if not index.from_jar(internal):
            continue                 # a project class: its setters may still be written by a later unit
        for prop in bean.findall(f"{{{BEANS_NS}}}property"):
            name = (prop.get("name") or "").strip()
            if not _PROPERTY_NAME.match(name):
                continue             # nested paths (a.b), indexed (a[0]): not judged
            if _has_setter(index, internal, name) is False:
                prop_line = _line_of(text, f'name="{name}"')
                findings.append(f"{path}" + (f" line {prop_line}" if prop_line else "") + f": property '{name}' of bean class "
                                f"'{class_name}' has no setter set{name[:1].upper()}{name[1:]}(...) in that class or its superclasses in this "
                                "build's dependency versions, so Spring cannot set it. Use a property the class has, or remove it.")
    return findings


def spring_beans_files(workspace: str, files: Iterable[str]) -> Dict[str, str]:
    """The Spring beans XML files among ``files`` (workspace-relative) -> their text. Cheap and side-effect free: the gate asks for its
    dependency repository only when this is not empty."""
    xml_files = [f for f in files if f.endswith(".xml") and os.path.basename(f) != "pom.xml"]
    texts: Dict[str, str] = {}
    for relative in xml_files:
        full = os.path.join(workspace, relative)
        try:
            with open(full, "r", encoding="utf-8") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError):
            continue
        if BEANS_NS in text:
            texts[relative] = text
    return texts


def spring_xml_findings(workspace: str, files: Iterable[str], jars_root: Optional[str]) -> List[str]:
    """Findings for the Spring beans XML files among ``files`` (workspace-relative), checked against every ``target/classes`` under the
    workspace and the jars under ``jars_root`` (the gate scope's Maven repository)."""
    texts = spring_beans_files(workspace, files)
    if not texts:
        return []
    class_dirs: List[str] = []
    for dirpath, dirnames, _ in os.walk(workspace):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "node_modules"]
        if os.path.basename(dirpath) == "target" and "classes" in dirnames:
            class_dirs.append(os.path.join(dirpath, "classes"))
    jars = ([os.path.join(dirpath, name) for dirpath, _, names in os.walk(jars_root) for name in names if name.endswith(".jar")]
            if jars_root and os.path.isdir(jars_root) else [])
    index = ClassIndex(class_dirs, jars)
    findings: List[str] = []
    for relative, text in texts.items():
        findings.extend(check_spring_xml(relative, text, index))
    return findings

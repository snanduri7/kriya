"""SPRING-XML-CLASS-RESOLUTION-001: the Maven compile gate refuses a Spring beans XML naming a class or property the build does not have.

Live (MEASURED, four runs of one goal: 20261212T165714-dc44553a, 20261213T070109-a692488f, 20261213T193543-86235690, 20261214T054429-1c95b257):
unit s6 wrote ignite-config.xml with ``gridFileSystemConfiguration`` -> ``org.apache.ignite.configuration.FileSystemConfiguration``; neither
exists in ignite-core 2.18.0, s6's gates never loaded the XML and passed it, and the application failed two units later where s8 could not
edit s6's file. Checked by hand against the real ignite-core 2.18.0 jar and the live project's own sealed dependency seed: both defects
found, the corrected file and the successful run's XMLs clean. These tests pin the mechanics on generated class files (real class-file
format, real jars) and the gate wiring through the real PolymorphicValidator with Maven scripted."""
from __future__ import annotations

import os
import struct
import zipfile
from unittest.mock import patch

from kriya.capabilities.spring_xml import ClassIndex, check_spring_xml, spring_xml_findings
from kriya.tools.validate import PolymorphicValidator

LIVE_XML = os.path.join(os.path.dirname(__file__), "fixtures", "convergence_drafts_1c95b257", "ignite-config.xml")


def class_file(name: str, super_name: str = "java/lang/Object", methods=()) -> bytes:
    """A minimal, well-formed class file: ``name`` extends ``super_name`` with ``methods`` [(name, descriptor)]."""
    pool, index = [], {}

    def utf8(text):
        key = ("u", text)
        if key not in index:
            raw = text.encode()
            pool.append(b"\x01" + struct.pack(">H", len(raw)) + raw)
            index[key] = len(pool)
        return index[key]

    def klass(text):
        key = ("c", text)
        if key not in index:
            target = utf8(text)
            pool.append(b"\x07" + struct.pack(">H", target))
            index[key] = len(pool)
        return index[key]

    this_index, super_index = klass(name), klass(super_name)
    method_bytes = b"".join(struct.pack(">HHHH", 1, utf8(m), utf8(d), 0) for m, d in methods)
    return (b"\xca\xfe\xba\xbe" + struct.pack(">HHH", 0, 61, len(pool) + 1) + b"".join(pool)
            + struct.pack(">HHHH", 0x21, this_index, super_index, 0) + struct.pack(">H", 0)
            + struct.pack(">H", len(methods)) + method_bytes + struct.pack(">H", 0))


IGNITE_CLASSES = {
    "org/apache/ignite/configuration/IgniteConfiguration": class_file(
        "org/apache/ignite/configuration/IgniteConfiguration", methods=[
            ("setIgniteInstanceName", "(Ljava/lang/String;)Lorg/apache/ignite/configuration/IgniteConfiguration;"),   # fluent setter
            ("setWorkDirectory", "(Ljava/lang/String;)Lorg/apache/ignite/configuration/IgniteConfiguration;"),
            ("setPeerClassLoadingEnabled", "(Z)Lorg/apache/ignite/configuration/IgniteConfiguration;"),
            ("setCacheConfiguration", "([Lorg/apache/ignite/configuration/CacheConfiguration;)Lorg/apache/ignite/configuration/IgniteConfiguration;")]),
    "org/apache/ignite/configuration/CacheConfiguration": class_file(
        "org/apache/ignite/configuration/CacheConfiguration", "javax/cache/configuration/MutableConfiguration", methods=[
            ("setCacheMode", "(Lorg/apache/ignite/cache/CacheMode;)Lorg/apache/ignite/configuration/CacheConfiguration;"),
            ("setAtomicityMode", "(Lorg/apache/ignite/cache/CacheAtomicityMode;)Lorg/apache/ignite/configuration/CacheConfiguration;"),
            ("setWriteSynchronizationMode", "(Lorg/apache/ignite/cache/CacheWriteSynchronizationMode;)Lorg/apache/ignite/configuration/CacheConfiguration;"),
            ("setName", "(Ljava/lang/String;)Lorg/apache/ignite/configuration/CacheConfiguration;")]),
}


def make_repository(root, classes=IGNITE_CLASSES):
    folder = os.path.join(root, "m2", "org", "apache", "ignite", "ignite-core", "2.18.0")
    os.makedirs(folder)
    with zipfile.ZipFile(os.path.join(folder, "ignite-core-2.18.0.jar"), "w") as jar:
        for name, data in classes.items():
            jar.writestr(name + ".class", data)
    return os.path.join(root, "m2")


def workspace_with(root, xml_text):
    resources = os.path.join(root, "ws", "src", "main", "resources")
    os.makedirs(resources)
    with open(os.path.join(resources, "ignite-config.xml"), "w", encoding="utf-8") as handle:
        handle.write(xml_text)
    with open(os.path.join(root, "ws", "pom.xml"), "w", encoding="utf-8") as handle:
        handle.write("<project/>\n")
    return os.path.join(root, "ws")


def corrected(text):
    start = text.index('        <property name="gridFileSystemConfiguration">')
    end = text.index("</property>", start) + len("</property>\n")
    return text[:start] + text[end:]


def test_the_live_xml_is_refused_for_the_class_and_the_property_and_the_corrected_one_passes(tmp_path):
    live = open(LIVE_XML, encoding="utf-8").read()
    m2 = make_repository(str(tmp_path))
    ws = workspace_with(str(tmp_path), live)
    findings = spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], m2)
    assert len(findings) == 2, findings
    assert "line 12: property 'gridFileSystemConfiguration'" in findings[0] and "setGridFileSystemConfiguration" in findings[0]
    assert "line 13: bean class 'org.apache.ignite.configuration.FileSystemConfiguration' is not in this build" in findings[1]
    with open(os.path.join(ws, "src", "main", "resources", "ignite-config.xml"), "w", encoding="utf-8") as handle:
        handle.write(corrected(live))
    assert spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], m2) == []


def _index(tmp_path, classes):
    m2 = make_repository(str(tmp_path), classes)
    return ClassIndex([], [os.path.join(d, n) for d, _, ns in os.walk(m2) for n in ns])


def _beans(body):
    return ('<beans xmlns="http://www.springframework.org/schema/beans">\n' + body + "\n</beans>\n")


def test_an_inherited_setter_is_found_and_an_unreadable_superclass_is_not_judged(tmp_path):
    classes = {"a/Base": class_file("a/Base", methods=[("setName", "(Ljava/lang/String;)V")]),
               "a/Child": class_file("a/Child", "a/Base"),
               "a/Orphan": class_file("a/Orphan", "b/NotHere")}
    index = _index(tmp_path, classes)
    assert check_spring_xml("x.xml", _beans('<bean class="a.Child"><property name="name" value="n"/></bean>'), index) == []
    assert check_spring_xml("x.xml", _beans('<bean class="a.Orphan"><property name="anything" value="n"/></bean>'), index) == []
    missing = check_spring_xml("x.xml", _beans('<bean class="a.Child"><property name="nmae" value="n"/></bean>'), index)
    assert len(missing) == 1 and "property 'nmae'" in missing[0]


def test_a_setter_with_two_arguments_is_not_a_property_setter(tmp_path):
    index = _index(tmp_path, {"a/C": class_file("a/C", methods=[("setPair", "(ILjava/lang/String;)V")])})
    assert len(check_spring_xml("x.xml", _beans('<bean class="a.C"><property name="pair" value="1"/></bean>'), index)) == 1


def test_what_cannot_be_judged_soundly_is_not_judged(tmp_path):
    index = _index(tmp_path, {"a/C": class_file("a/C")})
    for body in ('<bean class="java.util.ArrayList"/>', '<bean class="javax.sql.DataSource"/>', '<bean class="${impl.class}"/>',
                 '<bean factory-bean="f" factory-method="make" class="a.C"><property name="x" value="1"/></bean>',
                 '<bean class="a.C"><property name="nested.path" value="1"/></bean>', '<bean parent="p"/>'):
        assert check_spring_xml("x.xml", _beans(body), index) == [], body
    assert check_spring_xml("x.xml", "<project/>", index) == []            # not a Spring beans file
    assert check_spring_xml("x.xml", "<beans", index) == []                # not well-formed: other gates own it


def test_a_nested_class_in_dotted_form_resolves(tmp_path):
    index = _index(tmp_path, {"a/Outer$Inner": class_file("a/Outer$Inner")})
    assert check_spring_xml("x.xml", _beans('<bean class="a.Outer.Inner"/>'), index) == []
    assert check_spring_xml("x.xml", _beans('<bean class="a.Outer$Inner"/>'), index) == []


def test_project_classes_count_and_no_dependency_set_is_no_verdict(tmp_path):
    ws = workspace_with(str(tmp_path), _beans('<bean class="com.example.Mine"/>'))
    classes = os.path.join(ws, "target", "classes", "com", "example")
    os.makedirs(classes)
    with open(os.path.join(classes, "Mine.class"), "wb") as handle:
        handle.write(class_file("com/example/Mine"))
    m2 = make_repository(str(tmp_path))
    assert spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], m2) == []
    # no dependency jars at all: nothing can be judged - not even a class the project itself does not compile
    with open(os.path.join(ws, "src", "main", "resources", "ignite-config.xml"), "w", encoding="utf-8") as handle:
        handle.write(_beans('<bean class="org.apache.ignite.configuration.NotThere"/>'))
    assert spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], str(tmp_path / "empty")) == []
    assert spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], None) == []
    assert len(spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], m2)) == 1   # with the set, the same class is judged


def test_the_maven_compile_gate_refuses_the_live_xml_and_passes_the_corrected_one(tmp_path):
    live = open(LIVE_XML, encoding="utf-8").read()
    m2 = make_repository(str(tmp_path))
    ws = workspace_with(str(tmp_path), live)
    validator = PolymorphicValidator(ws)
    clean_build = {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": ""}
    with patch.object(PolymorphicValidator, "_run_maven_cmd", lambda self, goals, cwd, *a, **k: dict(clean_build)), \
            patch.object(PolymorphicValidator, "_maven_cache_dir", lambda self: m2):
        refused = validator.run_compile_check(["src/main/resources/ignite-config.xml"])
        with open(os.path.join(ws, "src", "main", "resources", "ignite-config.xml"), "w", encoding="utf-8") as handle:
            handle.write(corrected(live))
        passed = validator.run_compile_check(["src/main/resources/ignite-config.xml"])
    assert refused["success"] is False and "SPRING_XML_UNRESOLVED" in refused["output"]
    assert "src/main/resources/ignite-config.xml line 13" in refused["output"]
    assert passed["success"] is True and passed["output"] == "Maven compilation succeeded."


def test_the_gate_without_a_scope_repository_keeps_the_compile_verdict(tmp_path):
    ws = workspace_with(str(tmp_path), open(LIVE_XML, encoding="utf-8").read())
    clean_build = {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": ""}

    def no_scope(self):
        raise RuntimeError("no verification scope")

    with patch.object(PolymorphicValidator, "_run_maven_cmd", lambda self, goals, cwd, *a, **k: dict(clean_build)), \
            patch.object(PolymorphicValidator, "_maven_cache_dir", no_scope):
        result = PolymorphicValidator(ws).run_compile_check(["src/main/resources/ignite-config.xml"])
    assert result["success"] is True


def test_a_compile_without_a_spring_xml_never_asks_for_the_dependency_repository(tmp_path):
    """Found by the adjacent run (F9 test teardown, census tripwire): the check asked for the scope repository after EVERY successful compile."""
    ws = workspace_with(str(tmp_path), "<project/>\n")      # an XML that is not a Spring beans file
    clean_build = {"returncode": 0, "stdout": "BUILD SUCCESS", "stderr": ""}
    asked = []
    with patch.object(PolymorphicValidator, "_run_maven_cmd", lambda self, goals, cwd, *a, **k: dict(clean_build)), \
            patch.object(PolymorphicValidator, "_maven_cache_dir", lambda self: asked.append(1)):
        result = PolymorphicValidator(ws).run_compile_check(["pom.xml", "src/main/resources/ignite-config.xml"])
    assert result["success"] is True and asked == []


def test_a_project_class_a_later_unit_may_write_and_an_unfetched_package_are_never_judged(tmp_path):
    """A plan writes XML before the Java it names (s5/s6 before s8): a class outside every dependency package - not compiled YET, or from
    a dependency this scope did not fetch - is no verdict; and a project class's properties are never judged (its setters may come later)."""
    ws = workspace_with(str(tmp_path), _beans('<bean class="com.example.Later"/><bean class="org.unfetched.Thing"/>'
                                               '<bean class="com.example.Other"><property name="notYetWritten" value="1"/></bean>'))
    classes = os.path.join(ws, "target", "classes", "com", "example")
    os.makedirs(classes)
    with open(os.path.join(classes, "Other.class"), "wb") as handle:
        handle.write(class_file("com/example/Other"))
    m2 = make_repository(str(tmp_path))
    assert spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], m2) == []
    # ... while a missing class in a package the dependency DOES provide is still refused
    with open(os.path.join(ws, "src", "main", "resources", "ignite-config.xml"), "w", encoding="utf-8") as handle:
        handle.write(_beans('<bean class="org.apache.ignite.configuration.NoSuchConfiguration"/>'))
    assert len(spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], m2)) == 1


def test_a_jdk_class_in_a_package_a_jar_also_provides_is_never_judged(tmp_path):
    """Split packages: an xml-apis-style jar provides javax/xml/parsers while the JDK holds the rest of that package - a JDK class
    the jar lacks is not missing."""
    ws = workspace_with(str(tmp_path), _beans('<bean class="javax.xml.parsers.DocumentBuilderFactory"/>'))
    m2 = os.path.join(str(tmp_path), "m2")
    os.makedirs(m2)
    with zipfile.ZipFile(os.path.join(m2, "xml-apis-1.4.01.jar"), "w") as jar:
        jar.writestr("javax/xml/parsers/SAXParser.class", class_file("javax/xml/parsers/SAXParser"))
    assert spring_xml_findings(ws, ["src/main/resources/ignite-config.xml"], m2) == []

"""Brownfield callers (maven-resolver ef1d769, probe ci-probe-v1-23ed513, MEASURED): the Developer's ``find_callers``
answered "No callers found" for the qualified ``ConfigUtils.getBoolean`` and 8 of 34 files for the bare name, while
the structural index already held every one of the 59 calling members (``store.body_mentions``) and no query used it.

``CodeIntelligenceService.callers_of`` is that query. The fixture keeps the measured shapes (a static utility with two
overloads, one calling the other; qualified, wrapped, fully qualified, statically imported and field-initializer
calls; the JDK's ``Boolean.getBoolean``; a test caller) and adds every classification boundary: another type of the
same simple name, a project type with its own method of that name, a subtype, an instance receiver, an unqualified
call outside the declaring type. Each call line carries a ``// @marker``; the expectation table is keyed by marker, so
no line number is hand-counted.
"""
import textwrap

import pytest

from kriya.code_intel.service import CodeIntelligenceService

# The closed vocabularies, written out: these strings reach the Developer and are a contract (model.CALL_CLASSES / CALLERS_STATES).
SC, AMB, EXC = "structural_candidate", "ambiguous", "excluded"
OWNER = "org.acme.util.ConfigUtils"

FILES = {
    "lib/src/main/java/org/acme/util/ConfigUtils.java": '''\
        package org.acme.util;

        import java.util.Map;

        public final class ConfigUtils {
            public static boolean getBoolean(Map<?, ?> properties, boolean defaultValue) {
                Object value = properties.get("k");
                return value == null ? defaultValue : Boolean.parseBoolean(value.toString());
            }

            public static boolean getBoolean(Session session, boolean defaultValue) {
                return getBoolean(session.properties(), defaultValue); // @inside-owner
            }
        }
        ''',
    "lib/src/main/java/org/acme/util/Session.java": '''\
        package org.acme.util;

        import java.util.Map;

        public interface Session {
            Map<?, ?> properties();
        }
        ''',
    "lib/src/main/java/org/acme/util/SubConfig.java": '''\
        package org.acme.util;

        public class SubConfig extends ConfigUtils2 {
        }
        ''',
    "lib/src/main/java/org/acme/util/ConfigUtils2.java": '''\
        package org.acme.util;

        public class ConfigUtils2 extends ConfigUtils {
        }
        ''',
    "lib/src/main/java/org/acme/legacy/ConfigUtils.java": '''\
        package org.acme.legacy;

        public final class ConfigUtils {
            public static boolean getBoolean(String key) {
                return key.isEmpty();
            }
        }
        ''',
    "lib/src/main/java/org/acme/util/Flags.java": '''\
        package org.acme.util;

        public final class Flags {
            public static boolean getBoolean(String key) {
                return key.isEmpty();
            }
        }
        ''',
    "app/src/main/java/org/acme/app/Direct.java": '''\
        package org.acme.app;

        import java.util.Map;
        import org.acme.util.ConfigUtils;

        public class Direct {
            static final boolean FLAG = ConfigUtils.getBoolean((Map<?, ?>) null, false); // @field-init

            boolean run(Map<?, ?> m) {
                boolean a = ConfigUtils.getBoolean(m, true); // @direct
                boolean b = ConfigUtils
                        .getBoolean(m, false); // @wrapped
                return a && b && org.acme.util.ConfigUtils.getBoolean(m, true); // @fully-qualified
            }

            boolean twice(Map<?, ?> m) {
                return ConfigUtils.getBoolean(m, true) || ConfigUtils.getBoolean(m, false); // @two-on-a-line
            }
        }
        ''',
    "app/src/main/java/org/acme/app/StaticUser.java": '''\
        package org.acme.app;

        import static org.acme.util.ConfigUtils.getBoolean;

        import java.util.Map;

        public class StaticUser {
            boolean run(Map<?, ?> m) {
                return getBoolean(m, false); // @static-import
            }
        }
        ''',
    "app/src/main/java/org/acme/app/Others.java": '''\
        package org.acme.app;

        import java.util.Map;
        import org.acme.util.Flags;
        import org.acme.util.SubConfig;

        public class Others {
            interface Settings {
                boolean getBoolean(String key);
            }

            boolean jdk() {
                return Boolean.getBoolean("some.system.property"); // @jdk-type
            }

            boolean projectType() {
                return Flags.getBoolean("k"); // @other-project-type
            }

            boolean subtype(Map<?, ?> m) {
                return SubConfig.getBoolean(m, true); // @subtype
            }

            boolean instance(Settings settings) {
                return settings.getBoolean("k"); // @instance
            }

            boolean chained(Settings settings) {
                return this.pick(settings).getBoolean("k"); // @expression
            }

            Settings pick(Settings settings) {
                return settings;
            }
        }
        ''',
    "app/src/main/java/org/acme/app/Loose.java": '''\
        package org.acme.app;

        public abstract class Loose {
            boolean run() {
                return getBoolean(3); // @unqualified-outside
            }

            abstract boolean getBoolean(int value);
        }
        ''',
    "app/src/main/java/org/acme/app/LegacyUser.java": '''\
        package org.acme.app;

        import org.acme.legacy.ConfigUtils;

        public class LegacyUser {
            boolean run() {
                return ConfigUtils.getBoolean("k"); // @same-simple-name-other-import
            }
        }
        ''',
    "app/src/test/java/org/acme/app/DirectTest.java": '''\
        package org.acme.app;

        import java.util.Map;
        import org.acme.util.ConfigUtils;

        public class DirectTest {
            void testIt(Map<?, ?> m) {
                assert ConfigUtils.getBoolean(m, true); // @test-caller
            }
        }
        ''',
    "tools/helper.py": '''\
        def helper():
            return 1


        def use():
            return helper()
        ''',
}

# marker -> (class, calls on that line) for the query "org.acme.util.ConfigUtils.getBoolean"
EXPECTED = {
    "inside-owner": (SC, 1), "field-init": (SC, 1), "direct": (SC, 1), "wrapped": (SC, 1), "fully-qualified": (SC, 1),
    "two-on-a-line": (SC, 2), "static-import": (SC, 1), "test-caller": (SC, 1),
    "subtype": (AMB, 1), "instance": (AMB, 1), "expression": (AMB, 1), "unqualified-outside": (AMB, 1),
    "jdk-type": (EXC, 1), "other-project-type": (EXC, 1), "same-simple-name-other-import": (EXC, 1),
}


def build_workspace(root, extra=None):
    """Write the fixture under ``root`` and return its relative paths."""
    files = {**FILES, **(extra or {})}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text), encoding="utf-8")
    return sorted(files)


def marker_of(root, site):
    line = (root / site.path).read_text(encoding="utf-8").splitlines()[site.line - 1]
    assert "// @" in line, f"{site.path}:{site.line} is not a marked call line: {line!r}"
    return line.rsplit("// @", 1)[1].strip()


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    build_workspace(root)
    service = CodeIntelligenceService(str(root), str(tmp_path / "index.db"))
    report = service.refresh()
    assert not report.states, report.states  # every fixture file parses cleanly
    yield root, service
    service.close()


def test_the_vocabularies_are_closed_and_spelled_as_the_developer_reads_them():
    from kriya.code_intel import model

    assert model.CALL_CLASSES == (SC, AMB, EXC)
    assert model.CALLERS_STATES == ("COMPLETE", "TARGET_NOT_FOUND", "UNSUPPORTED_LANGUAGE", "TOO_MANY_MENTIONS",
                                    "UNREADABLE_FILES", "NO_TERM_INDEX")


def test_every_written_call_is_found_once_and_classified(workspace):
    root, service = workspace
    result = service.callers_of(f"{OWNER}.getBoolean")
    assert result.state == "COMPLETE" and result.complete and result.unreadable == ()
    assert sorted(t.declaration.start_line for t in result.targets) == [6, 11]  # both overloads, one answer
    assert {t.lookup_key for t in result.targets} == {f"{OWNER}.getBoolean"}
    found = {}
    for site in result.sites:
        found.setdefault(marker_of(root, site), []).append(site.classification)
    assert found == {marker: [classification] * count for marker, (classification, count) in EXPECTED.items()}
    assert len(result.sites) == sum(count for _cls, count in EXPECTED.values())
    assert all(site.reason for site in result.sites)


def test_sites_carry_their_enclosing_declaration_and_test_flag(workspace):
    root, service = workspace
    by_marker = {marker_of(root, s): s for s in service.callers_of(f"{OWNER}.getBoolean").sites}
    assert by_marker["direct"].enclosing_key == "org.acme.app.Direct.run"
    assert by_marker["direct"].enclosing_kind == "method" and by_marker["direct"].enclosing_id
    assert by_marker["wrapped"].enclosing_key == "org.acme.app.Direct.run"
    assert by_marker["wrapped"].receiver == "ConfigUtils"  # whitespace of the wrapped call removed
    assert by_marker["field-init"].enclosing_key == "org.acme.app.Direct.FLAG"
    assert by_marker["field-init"].enclosing_kind == "field"
    assert by_marker["inside-owner"].enclosing_key == f"{OWNER}.getBoolean" and by_marker["inside-owner"].receiver is None
    assert by_marker["fully-qualified"].receiver == OWNER
    assert by_marker["test-caller"].in_test is True
    assert [m for m, s in by_marker.items() if s.in_test] == ["test-caller"]


def test_the_suffix_form_resolves_both_types_of_that_name_and_says_so(workspace):
    """``ConfigUtils.getBoolean`` names two declaring types here: each call is a candidate of the one its file
    imports, and the answer's targets show both - the query, not the classifier, was ambiguous."""
    root, service = workspace
    result = service.callers_of("ConfigUtils.getBoolean")
    assert {t.lookup_key for t in result.targets} == {f"{OWNER}.getBoolean", "org.acme.legacy.ConfigUtils.getBoolean"}
    classes = {marker_of(root, s): s.classification for s in result.sites}
    assert classes["same-simple-name-other-import"] == SC and classes["direct"] == SC
    assert classes["jdk-type"] == EXC and classes["other-project-type"] == EXC


def test_the_bare_name_takes_every_declaring_type_as_a_target(workspace):
    root, service = workspace
    result = service.callers_of("getBoolean")
    assert len({t.lookup_key for t in result.targets}) >= 4  # util.ConfigUtils, legacy.ConfigUtils, Flags, Settings, Loose
    classes = {marker_of(root, s): s.classification for s in result.sites}
    assert classes["other-project-type"] == SC  # Flags.getBoolean is now a target's own call
    assert classes["jdk-type"] == EXC  # still not a repository type
    assert classes["instance"] == AMB  # an instance receiver is never resolved structurally


def test_a_name_mentioned_too_widely_is_refused_with_its_count_never_cut(workspace):
    _root, service = workspace
    result = service.callers_of(f"{OWNER}.getBoolean", limit=2)
    assert result.state == "TOO_MANY_MENTIONS" and not result.complete
    assert result.sites == () and result.mention_count is not None and result.mention_count > 2
    assert result.targets  # the declarations are still named


def test_an_unknown_name_and_a_non_java_target_are_typed_not_empty_answers(workspace):
    _root, service = workspace
    missing = service.callers_of("ConfigUtils.noSuchMethod")
    assert missing.state == "TARGET_NOT_FOUND" and missing.sites == () and not missing.complete
    python = service.callers_of("helper")
    assert python.state == "UNSUPPORTED_LANGUAGE" and python.targets and not python.complete
    assert service.callers_of("ConfigUtils").state == "TARGET_NOT_FOUND"  # a type is not a callable


def test_a_vanished_calling_file_makes_the_answer_incomplete_not_shorter(workspace):
    root, service = workspace
    gone = "app/src/main/java/org/acme/app/StaticUser.java"
    (root / gone).unlink()
    result = service.callers_of(f"{OWNER}.getBoolean")  # the baseline still lists the file's members
    assert result.state == "UNREADABLE_FILES" and not result.complete
    assert result.unreadable == (gone,)
    assert "direct" in {marker_of(root, s) for s in result.sites}  # the readable files are still answered


def test_the_current_view_answers_from_the_current_bytes(workspace):
    """A call added (and one removed) after indexing: the answer follows the worktree, the stored index is untouched."""
    root, service = workspace
    added = root / "app/src/main/java/org/acme/app/Added.java"
    added.write_text(textwrap.dedent('''\
        package org.acme.app;

        import org.acme.util.ConfigUtils;

        public class Added {
            boolean run() {
                return ConfigUtils.getBoolean((java.util.Map<?, ?>) null, true); // @added-after-indexing
            }
        }
        '''), encoding="utf-8")
    direct_test = root / "app/src/test/java/org/acme/app/DirectTest.java"
    direct_test.write_text(direct_test.read_text(encoding="utf-8").replace(
        "assert ConfigUtils.getBoolean(m, true);", "assert m != null;"), encoding="utf-8")
    stale = {marker_of(root, s) for s in service.callers_of(f"{OWNER}.getBoolean").sites}
    assert "added-after-indexing" not in stale  # the baseline does not know the new file
    current = service.current_view().callers_of(f"{OWNER}.getBoolean")
    markers = {marker_of(root, s) for s in current.sites}
    assert "added-after-indexing" in markers and "test-caller" not in markers
    assert current.state == "COMPLETE"
    assert "app/src/main/java/org/acme/app/Added.java" not in service.store.file_states()  # nothing was published


# ----------------------------------------------------------------------------- MR-2 run 7: the external-callee localization floor

RUN7_SUBSTITUTOR = "src/main/java/org/apache/commons/text/StringSubstitutor.java"
RUN7_FILES = {
    RUN7_SUBSTITUTOR: '''\
        package org.apache.commons.text;

        import org.apache.commons.lang3.Validate;

        public class StringSubstitutor {
            private Object prefixMatcher;
            private Object suffixMatcher;

            public StringSubstitutor setVariablePrefix(final char prefix) {
                return setVariablePrefixMatcher(new Object());
            }

            public StringSubstitutor setVariablePrefix(final String prefix) {
                Validate.isTrue(prefix != null, "Variable prefix must not be null!");
                return setVariablePrefixMatcher(prefix);
            }

            public StringSubstitutor setVariablePrefixMatcher(final Object prefixMatcher) {
                Validate.isTrue(prefixMatcher != null, "Variable prefix matcher must not be null!");
                this.prefixMatcher = prefixMatcher;
                return this;
            }

            public StringSubstitutor setVariableSuffix(final char suffix) {
                return setVariableSuffixMatcher(new Object());
            }

            public StringSubstitutor setVariableSuffix(final String suffix) {
                Validate.isTrue(suffix != null, "Variable suffix must not be null!");
                return setVariableSuffixMatcher(suffix);
            }

            public StringSubstitutor setVariableSuffixMatcher(final Object suffixMatcher) {
                Validate.isTrue(suffixMatcher != null, "Variable suffix matcher must not be null!");
                this.suffixMatcher = suffixMatcher;
                return this;
            }

            public boolean unrelated(final Flag flag) {
                return flag.isTrue();
            }
        }
        ''',
    "src/main/java/org/apache/commons/text/Flag.java": '''\
        package org.apache.commons.text;

        public interface Flag {
            boolean isTrue();
        }
        ''',
}
RUN7_GOAL = ('In the commons-text repository, replace each of the 11 calls of the form Validate.isTrue(x != null, "message") under '
             'src/main/java with Validate.notNullArgument(x, "message"): in org.apache.commons.text.StringSubstitutor the four setters for '
             'the variable prefix, prefix matcher, suffix and suffix matcher. notNullArgument must not delegate to notNull or to '
             'Objects.requireNonNull.')
RUN7_SETTERS = ["StringSubstitutor.setVariablePrefix", "StringSubstitutor.setVariablePrefixMatcher",
                "StringSubstitutor.setVariableSuffix", "StringSubstitutor.setVariableSuffixMatcher"]


def test_a_dependency_callee_the_goal_names_puts_every_calling_member_of_a_target_into_the_developer_package(tmp_path):
    """LOCALIZATION-EXTERNAL-CALLEE-FLOOR-001 (MR-2 run 7, MEASURED: the model-consulted localization kept two of the four setters and the
    two String overloads stayed unmigrated). Validate is commons-lang3's: ``callers_of`` finds nothing (no declaration here) and the floor
    must still name every member holding a written ``Validate.isTrue`` call - the overloaded String setters included - and those members
    must reach the known-target package of a target too large to be shown whole. An unrelated ``isTrue`` on another receiver is not a site.
    Negative control: when the repository declares ``Validate`` itself, it is not external and the floor adds nothing (callers_of's)."""
    from kriya.workflow.context_budget import build_known_target_context
    from kriya.workflow.goal_facts import external_callee_member_hints

    root = tmp_path / "ws"
    for rel, text in RUN7_FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text), encoding="utf-8")
    service = CodeIntelligenceService(str(root), str(tmp_path / "index.db"))
    try:
        assert not service.refresh().states
        view = service.current_view()
        assert view.callers_of("Validate.isTrue").state == "TARGET_NOT_FOUND"
        hints = external_callee_member_hints(view, RUN7_GOAL)
    finally:
        service.close()
    assert hints == {RUN7_SUBSTITUTOR: RUN7_SETTERS}, hints
    rendered, package = build_known_target_context([RUN7_SUBSTITUTOR], str(root), None, 900, member_hints=hints)
    assert not [item for item in package.relevant_files if item.tier == "full"], "the fixture must exercise the member-level package"
    for message in ("Variable prefix must not be null!", "Variable prefix matcher must not be null!",
                    "Variable suffix must not be null!", "Variable suffix matcher must not be null!"):
        assert message in rendered, f"{message!r} missing from the Developer's package"

    declared = tmp_path / "declared"
    for rel, text in {**RUN7_FILES, "src/main/java/org/apache/commons/lang3/Validate.java": '''\
            package org.apache.commons.lang3;

            public final class Validate {
                public static void isTrue(final boolean expression, final String message) {
                }
            }
            '''}.items():
        (declared / rel).parent.mkdir(parents=True, exist_ok=True)
        (declared / rel).write_text(textwrap.dedent(text), encoding="utf-8")
    service = CodeIntelligenceService(str(declared), str(tmp_path / "declared.db"))
    try:
        assert not service.refresh().states
        assert external_callee_member_hints(service.current_view(), RUN7_GOAL) == {}
    finally:
        service.close()

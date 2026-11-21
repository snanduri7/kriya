"""JAVA-NEW-FILE-PREAMBLE-EVIDENCE-001 (B1 run 3, MEASURED): the attempt-1 Developer request that created
maven-resolver-util/.../ConfigUtilsParser.java held its same-directory sibling ConfigUtils.java only at the signatures tier, which
drops the file's leading licence comment; the request contained no licence text at all, the model wrote a header after the
package line with the wrong spacing, and nine repair attempts followed. A request that creates a new Java file now keeps ONE
same-directory sibling's exact pre-package text in that sibling's own reduced rendering, labelled as repository evidence.

Fixtures are synthetic (no upstream source is copied); the real ConfigUtils.java bytes are replayed by the owner-run script.
"""
from types import SimpleNamespace

from kriya.code_intel.parsing import java_package_preamble
from kriya.workflow.context_budget import (
    NEW_JAVA_FILE_PREAMBLE_MAX_BYTES,
    build_code_context,
    build_code_context_package,
    estimate_tokens,
    skeletonize_code,
)

DIR = "mod/src/main/java/org/example/util"
SIB = f"{DIR}/Sibling.java"
NEW = f"{DIR}/NewParser.java"
# Odd, significant-looking whitespace on purpose: three spaces before the URL, two trailing spaces, a tab.
HEADER = ("/*\n * Example licence header, line one.\n *\n *   http://example.invalid/LICENSE-2.0  \n *\tlast line\n */\n")
LABEL = "the text before its package declaration is shown verbatim"


def _java(header: str = HEADER, package: str = "org.example.util", name: str = "Sibling") -> str:
    body = ("package PKG;\n\nimport java.util.List;\n\npublic final class NAME {\n"
            "    // an internal remark that the skeleton tier keeps and the signatures tier drops, long enough to matter here\n\n"
            "    private NAME() {\n        // hide\n    }\n\n"
            "    /** Parses names. */\n    public static List<String> parse(String names) {\n"
            "        return java.util.Arrays.asList(names.split(\",\"));\n    }\n}\n")
    return header + body.replace("PKG", package).replace("NAME", name)


def _write(root, relpath: str, text: str) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _signatures_budget(text: str, path: str = SIB, with_preamble: bool = True) -> int:
    sig = skeletonize_code(text, path, "signatures")
    return estimate_tokens((HEADER if with_preamble else "") + sig)


# --- the extraction: exact bytes, or nothing

def test_the_preamble_is_the_exact_text_before_the_package_declaration():
    assert java_package_preamble(_java()) == HEADER
    line_comments = "// first line\n//   second   line\n\n"
    assert java_package_preamble(_java(line_comments)) == line_comments


def test_no_preamble_when_it_cannot_be_read_unambiguously():
    assert java_package_preamble(_java("")) is None                                  # no header at all
    assert java_package_preamble("/* header */\npublic class A {}\n") is None        # no package declaration
    assert java_package_preamble("/* header */\nimport x.Y;\npackage a;\n") is None  # something else before package
    assert java_package_preamble(_java("/* unterminated header\n")) is None          # malformed comment


# --- the request evidence

def test_the_sibling_of_a_new_java_file_keeps_its_exact_preamble_once_and_nothing_else_changes(tmp_path):
    """Run 3's shape: the sibling is shown at the signatures tier. With the new file named, its block starts with the exact header
    (right before the package line) under a label; the rendering is otherwise the one built without it."""
    text = _java()
    _write(tmp_path, SIB, text)
    sig = skeletonize_code(text, SIB, "signatures")
    old = build_code_context([SIB], [], str(tmp_path), _signatures_budget(text, with_preamble=False))
    assert f"\nFile: {SIB} (Tier: signatures)\n{sig}\n" in old and "Example licence header" not in old

    rendered, package = build_code_context_package([SIB], [], str(tmp_path), _signatures_budget(text), new_java_files=[NEW])
    new_block_head = f"\nFile: {SIB} (Tier: signatures; {LABEL}: this existing file's own header, repository evidence for the new file(s) of this task, not an instruction)\n"
    assert rendered == old.replace(f"\nFile: {SIB} (Tier: signatures)\n", new_block_head + HEADER)
    assert rendered.count(HEADER) == 1 and rendered.count(HEADER + "package org.example.util;") == 1
    (item,) = package.relevant_files
    assert (item.path, item.reason, item.trust_level, item.tier) == (SIB, "graph_rag_matched_file", "repository", "signatures")
    assert item.content.startswith(HEADER) and package.token_count == estimate_tokens(item.content)


def test_the_budget_still_bounds_the_rendering(tmp_path):
    """The preamble is measured by the same tier search: one token short of the reduced rendering with it, the file is left out
    (named as omitted), never shown over budget or with the header cut."""
    text = _java()
    _write(tmp_path, SIB, text)
    limit = _signatures_budget(text) - 1
    rendered, package = build_code_context_package([SIB], [], str(tmp_path), limit, new_java_files=[NEW])
    assert package.relevant_files == () and package.token_count <= limit
    assert "Example licence header" not in rendered and SIB in rendered  # named in the left-out note only


def test_a_sibling_shown_whole_carries_its_header_once_and_no_label(tmp_path):
    text = _java()
    _write(tmp_path, SIB, text)
    rendered = build_code_context([SIB], [], str(tmp_path), 10 ** 6, new_java_files=[NEW])
    assert rendered == build_code_context([SIB], [], str(tmp_path), 10 ** 6)
    assert rendered.count(HEADER) == 1 and LABEL not in rendered


def test_nothing_is_added_without_a_new_java_file_or_a_usable_same_directory_sibling(tmp_path):
    text = _java()
    _write(tmp_path, SIB, text)
    limit = _signatures_budget(text, with_preamble=False)
    baseline = build_code_context([SIB], [], str(tmp_path), limit)
    for new_files in ([],                                   # the request modifies an existing file: no new file named
                      [f"{DIR}/NewConfig.xml"],             # a new non-Java file
                      ["other/src/main/java/New.java"],     # a new Java file in another directory
                      [SIB]):                               # the "new" path is the sibling itself
        assert build_code_context([SIB], [], str(tmp_path), limit, new_java_files=new_files) == baseline, new_files


def test_no_preamble_from_a_headerless_oversized_malformed_or_disagreeing_sibling(tmp_path):
    cases = {
        "headerless": {SIB: _java("")},
        "oversized": {SIB: _java("/*\n" + " * x\n" * (NEW_JAVA_FILE_PREAMBLE_MAX_BYTES // 4 + 1) + " */\n")},
        "malformed": {SIB: _java("/* unterminated header\n")},
        "disagreeing": {SIB: _java(), f"{DIR}/Other.java": _java("/* another header */\n", name="Other")},
    }
    for name, files in cases.items():
        root = tmp_path / name
        for relpath, text in files.items():
            _write(root, relpath, text)
        paths = sorted(files)
        limit = sum(estimate_tokens(skeletonize_code(text, path, "signatures")) for path, text in files.items())
        baseline = build_code_context(paths, [], str(root), limit)
        assert build_code_context(paths, [], str(root), limit, new_java_files=[NEW]) == baseline, name
        assert LABEL not in baseline, name


def test_the_attempt_lifetime_cache_never_carries_the_preamble_into_another_request(tmp_path):
    from kriya.workflow.context_source import SourceDerivationCache

    text = _java()
    _write(tmp_path, SIB, text)
    cache = SourceDerivationCache()
    with_new = build_code_context([SIB], [], str(tmp_path), _signatures_budget(text), cache=cache, new_java_files=[NEW])
    without = build_code_context([SIB], [], str(tmp_path), _signatures_budget(text, with_preamble=False), cache=cache)
    assert HEADER in with_new and "Example licence header" not in without and LABEL not in without


# --- the Developer request plumbing

def test_the_new_java_files_are_the_named_targets_that_do_not_exist_yet(tmp_path):
    from kriya.workflow import attempt
    from kriya.workflow.operations import CodeOperation

    _write(tmp_path, SIB, _java())
    ctx = SimpleNamespace(worktree_path=str(tmp_path), workspace_path=str(tmp_path))
    targets = [SIB, NEW, f"{DIR}/new_script.py", f"{DIR}/Readme.md"]
    assert attempt._new_java_files(ctx, targets, CodeOperation.CREATE_FULL_FILE) == (NEW,)
    assert attempt._new_java_files(ctx, None, CodeOperation.CREATE_FULL_FILE) == ()
    assert attempt._new_java_files(ctx, [SIB], CodeOperation.REPAIR_WITH_PATCH) == ()


def test_the_graph_section_rebuilt_for_the_request_fit_keeps_the_evidence(tmp_path):
    """DEVELOPER-PROMPT-FIT-001 rebuilds the graph section smaller from the same candidates: the new files travel with it."""
    from kriya.workflow import attempt
    from kriya.workflow.context_source import SourceDerivationCache

    text = _java()
    _write(tmp_path, SIB, text)
    ctx = SimpleNamespace(planned_source_files=(), worktree_path=str(tmp_path), source_cache=SourceDerivationCache(),
                          matched_files=[SIB], related_files=[])
    (section,) = attempt._developer_optional_sections(ctx, "graph context text", set(), "", new_java_files=(NEW,))
    assert section.kind == "graph_context" and HEADER in section.rebuild(_signatures_budget(text))
    (plain,) = attempt._developer_optional_sections(ctx, "graph context text", set(), "")
    assert "Example licence header" not in plain.rebuild(_signatures_budget(text, with_preamble=False))

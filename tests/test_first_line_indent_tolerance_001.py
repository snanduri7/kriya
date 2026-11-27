"""FIRST-LINE-INDENT-TOLERANCE-001 (owner GO 2026-11-27): the canonical edit engine's one narrow first-line indentation repair.

MEASURED: in three recorded patches (probes self-correction-6turn-live-20261127T131509Z and -qwenargs-live-20261127T140115Z) the pinned
Qwen dropped the leading indentation of the FIRST line of each multi-line SEARCH block while every later line kept the file's own; the
single-shift rule refused all three (INDENTATION_STYLE_MISMATCH). Recorded-patch replay: tests/test_qwen_tool_arguments_001.py.
"""

import pytest

from kriya.repository.snapshot import FileIntegrityError
from kriya.workflow.file_integrity import AnchoredReplace, apply_line_block_edits

SOURCE = """class VetController {

    @PreAuthorize("hasRole(@roles.VET_ADMIN)")
    @Override
    public ResponseEntity<List<VetDto>> listVets() {
        return ok(all());
    }

    void other() {
    }
}
"""
QWEN_SEARCH = '@PreAuthorize("hasRole(@roles.VET_ADMIN)")\n    @Override\n    public ResponseEntity<List<VetDto>> listVets() {'
QWEN_REPLACE = '@PreAuthorize("hasRole(@roles.VET_ADMIN)")\n    public ResponseEntity<List<VetDto>> listVets(String specialty) {'


def _apply(source, search, replace):
    return apply_line_block_edits(source, [AnchoredReplace("#1", search, replace)])


def test_the_qwen_shape_applies_with_the_first_line_indentation_restored_and_nothing_else_changed():
    result = _apply(SOURCE, QWEN_SEARCH, QWEN_REPLACE)
    expected = SOURCE.replace('    @PreAuthorize("hasRole(@roles.VET_ADMIN)")\n    @Override\n    public ResponseEntity<List<VetDto>> listVets() {',
                              '    @PreAuthorize("hasRole(@roles.VET_ADMIN)")\n    public ResponseEntity<List<VetDto>> listVets(String specialty) {')
    assert result.text == expected                                                # byte-exact: only the intended lines changed
    assert result.applied[0].tolerant and result.applied[0].first_line_indent_restored


def test_exact_and_single_shift_matching_stay_first_and_never_report_the_repair():
    exact = _apply(SOURCE, "    " + QWEN_SEARCH, "    " + QWEN_REPLACE)
    assert exact.text == _apply(SOURCE, QWEN_SEARCH, QWEN_REPLACE).text and not exact.applied[0].tolerant
    shifted = _apply(SOURCE, "\n".join(line[4:] for line in ("    " + QWEN_SEARCH).split("\n")),
                     "\n".join(line[4:] for line in ("    " + QWEN_REPLACE).split("\n")))
    assert shifted.applied[0].tolerant and not shifted.applied[0].first_line_indent_restored


def test_two_possible_matches_are_refused_as_ambiguous():
    doubled = SOURCE.replace("    void other() {", "    @PreAuthorize(\"hasRole(@roles.VET_ADMIN)\")\n    @Override\n"
                             "    public ResponseEntity<List<VetDto>> listVets() {\n    }\n\n    void other() {")
    with pytest.raises(FileIntegrityError) as refused:
        _apply(doubled, QWEN_SEARCH, QWEN_REPLACE)
    assert refused.value.reason_code == "ANCHOR_AMBIGUOUS"


def test_a_non_whitespace_difference_is_never_tolerated():
    with pytest.raises(FileIntegrityError) as refused:
        _apply(SOURCE, QWEN_SEARCH.replace("VET_ADMIN", "VET_ADMlN"), QWEN_REPLACE)
    assert refused.value.reason_code == "ANCHOR_NOT_FOUND"


def test_a_replacement_first_line_whose_indentation_cannot_be_inferred_is_refused():
    with pytest.raises(FileIntegrityError) as refused:
        _apply(SOURCE, QWEN_SEARCH, "  " + QWEN_REPLACE)        # SEARCH first line at 0, REPLACE first line at 2: which one is meant?
    assert refused.value.reason_code == "INDENTATION_STYLE_MISMATCH" and "cannot be inferred" in str(refused.value)


def test_conflicting_indentation_in_the_other_lines_keeps_the_original_refusal():
    conflicting = '@PreAuthorize("hasRole(@roles.VET_ADMIN)")\n  @Override\n    public ResponseEntity<List<VetDto>> listVets() {'
    with pytest.raises(FileIntegrityError) as refused:
        _apply(SOURCE, conflicting, QWEN_REPLACE)
    assert refused.value.reason_code == "INDENTATION_STYLE_MISMATCH" and "one consistent shift" in str(refused.value)


def test_a_single_line_block_is_outside_the_repair():
    # one line: there is no "rest" to anchor the indentation on; the existing single-shift rule decides (it maps cleanly here)
    result = _apply(SOURCE, '@PreAuthorize("hasRole(@roles.VET_ADMIN)")', '@Secured("VET_ADMIN")')
    assert '    @Secured("VET_ADMIN")' in result.text and not result.applied[0].first_line_indent_restored

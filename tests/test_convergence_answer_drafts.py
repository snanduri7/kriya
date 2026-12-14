"""CONVERGENCE-ANSWER-DRAFTS-001: the convergence loop applies the model's FINAL draft, never refuses a correct answer on a format slip.

Live run 20261214T054429-1c95b257 (Kriya 0.0.38) stopped CONVERGENCE_NO_PROGRESS at s8: both repair answers (sealed calls 43 and 44, the
fixtures here) ended with the correct fix (drop the gridFileSystemConfiguration property naming a class Ignite 2.18 does not have), but
(1) the block headers ended in four '>' and (2) the model revised itself in prose between blocks ("Wait - removing the property is
cleaner"), so the strict protocol refused each WHOLE answer and nothing was ever applied. The intake reads a header with extra '>' as that
header and, only when the strict parse refuses text after a block, keeps the LAST draft (the blocks after the last prose) and parses it with
the unchanged protocol. Earlier drafts and prose are never applied; payload lines are never rewritten; gates still judge the result."""
from __future__ import annotations

from pathlib import Path

import pytest

from kriya.workflow.convergence import apply_answer

FIXTURES = Path(__file__).parent / "fixtures" / "convergence_drafts_1c95b257"
XML = "src/main/resources/ignite-config.xml"
MAIN = "src/main/java/com/example/MainApplication.java"
PLANNED = [MAIN, "pom.xml", XML]


def _files():
    return {MAIN: "class MainApplication {}\n", "pom.xml": "<project/>\n", XML: (FIXTURES / "ignite-config.xml").read_text(encoding="utf-8")}


@pytest.mark.parametrize("call", [43, 44])
def test_the_live_answers_apply_their_final_draft(call):
    answer = (FIXTURES / f"answer_call{call}.txt").read_text(encoding="utf-8")
    changes, refusals = apply_answer(answer, planned=PLANNED, files=_files())
    assert refusals == [] and sorted(changes) == [XML], refusals
    assert 'class="org.apache.ignite.configuration.FileSystemConfiguration"' not in changes[XML]
    assert '<property name="gridFileSystemConfiguration">' not in changes[XML]
    assert 'class="org.apache.ignite.configuration.IgniteConfiguration"' in changes[XML]   # the rest of the file is intact


def test_a_header_glued_to_its_first_search_line_is_split():
    answer = ('<<<KRIYA:EDIT path="pom.xml">>>><<<KRIYA:SEARCH>>>\n<project/>\n<<<KRIYA:REPLACE>>>\n<project>g</project>\n<<<KRIYA:END_EDIT>>>\n')
    changes, refusals = apply_answer(answer, planned=PLANNED, files=_files())
    assert refusals == [] and changes == {"pom.xml": "<project>g</project>\n"}


def test_an_earlier_draft_is_never_applied_even_partly():
    answer = (FIXTURES / "answer_call44.txt").read_text(encoding="utf-8")
    changes, _ = apply_answer(answer, planned=PLANNED, files=_files())
    assert "jobWorkDirectory" not in changes[XML]   # the first draft's edit


def test_a_header_with_extra_brackets_is_that_header_and_nothing_else_changes():
    answer = '<<<KRIYA:FILE path="pom.xml">>>>\n<project>\n<!-- ">>>> stays as written -->\n</project>\n<<<KRIYA:END_FILE>>>\n'
    changes, refusals = apply_answer(answer, planned=PLANNED, files=_files())
    assert refusals == [] and changes == {"pom.xml": '<project>\n<!-- ">>>> stays as written -->\n</project>\n'}


def test_a_well_formed_answer_with_two_edit_blocks_is_unchanged():
    files = {**_files(), "pom.xml": "<a/>\n<b/>\n"}
    answer = ('<<<KRIYA:EDIT path="pom.xml">>>\n<<<KRIYA:SEARCH>>>\n<a/>\n<<<KRIYA:REPLACE>>>\n<a>1</a>\n<<<KRIYA:END_EDIT>>>\n'
              '<<<KRIYA:EDIT path="pom.xml">>>\n<<<KRIYA:SEARCH>>>\n<b/>\n<<<KRIYA:REPLACE>>>\n<b>2</b>\n<<<KRIYA:END_EDIT>>>\n')
    changes, refusals = apply_answer(answer, planned=PLANNED, files=files)
    assert refusals == [] and changes == {"pom.xml": "<a>1</a>\n<b>2</b>\n"}   # two blocks of ONE draft both apply (no prose between)


def test_a_final_draft_that_is_itself_malformed_is_refused_with_the_fix_named():
    answer = ('<<<KRIYA:FILE path="pom.xml">>>\n<project/>\n<<<KRIYA:END_FILE>>>\nWait, better:\n'
              '<<<KRIYA:FILE path="pom.xml">>>\n<project>x</project>\n')   # no end marker
    changes, refusals = apply_answer(answer, planned=PLANNED, files=_files())
    assert changes == {} and len(refusals) == 1 and "missing <<<KRIYA:END_FILE>>>" in refusals[0]
    assert "one final set of blocks" in refusals[0]


def test_prose_after_the_only_block_still_applies_that_block():
    answer = '<<<KRIYA:FILE path="pom.xml">>>\n<project>y</project>\n<<<KRIYA:END_FILE>>>\nThis removes the bad property.\n'
    changes, refusals = apply_answer(answer, planned=PLANNED, files=_files())
    assert refusals == [] and changes == {"pom.xml": "<project>y</project>\n"}


def test_a_path_outside_the_plan_in_any_draft_still_refuses_everything():
    answer = ('<<<KRIYA:FILE path="secrets.txt">>>\nx\n<<<KRIYA:END_FILE>>>\nWait:\n'
              '<<<KRIYA:FILE path="pom.xml">>>\n<project>z</project>\n<<<KRIYA:END_FILE>>>\n')
    changes, refusals = apply_answer(answer, planned=PLANNED, files=_files())
    assert changes == {} and "secrets.txt is not a file of the approved plan" in refusals[0]


def test_an_ordinary_two_file_answer_with_prose_between_applies_both_files():
    answer = ('Fix the pom:\n<<<KRIYA:FILE path="pom.xml">>>\n<project>p</project>\n<<<KRIYA:END_FILE>>>\nNow the main class:\n'
              f'<<<KRIYA:FILE path="{MAIN}">>>\nclass MainApplication {{ int x; }}\n<<<KRIYA:END_FILE>>>\n')
    changes, refusals = apply_answer(answer, planned=PLANNED, files=_files())
    assert refusals == [] and sorted(changes) == sorted(["pom.xml", MAIN])


def test_a_revision_that_would_drop_an_earlier_file_is_refused_with_the_file_named():
    answer = ('<<<KRIYA:FILE path="pom.xml">>>\n<project>p</project>\n<<<KRIYA:END_FILE>>>\n'
              f'<<<KRIYA:FILE path="{MAIN}">>>\nclass A {{}}\n<<<KRIYA:END_FILE>>>\nWait, better:\n'
              f'<<<KRIYA:FILE path="{MAIN}">>>\nclass B {{}}\n<<<KRIYA:END_FILE>>>\n')
    changes, refusals = apply_answer(answer, planned=PLANNED, files=_files())
    assert changes == {} and "but not pom.xml" in refusals[0]

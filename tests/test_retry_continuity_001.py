"""RETRY-CONTINUITY-001 (Run 9 s3, MEASURED): attempt 1's answer for the FIRST file was refused by the operation
contract; the two answers after it were well formed but were refused with it, never recorded, and the targeted retry
(the refused file only) then failed INCOMPLETE GENERATION - a third attempt regenerated both and the run ran out of
budget. The contract loop now judges every file of a refused attempt; what cleared is carried into the next attempt
(S1-SIBLING-REUSE-001's fold-in), where it meets the same contract, anchor authority and writer again. Nothing of a
refused attempt is written, and a carried answer is never accepted on its own authority.
"""
from types import SimpleNamespace

import pytest
from test_agentic_core_d3_self_correction_rebinding import GREEN, _run

from kriya.workflow import attempt as attempt_module
from kriya.workflow import candidate_transaction
from kriya.workflow.state import GenerationState

pytestmark = pytest.mark.usefixtures("requirements_closed", "complete_change_approved")

A, B, C = "pkg/a.py", "pkg/b.py", "pkg/c.py"
BASE3 = {"pkg/__init__.py": "", A: "def a():\n    return 1\n", B: "def b():\n    return 20\n", C: "def c():\n    return 30\n"}
GOAL3 = "Make a() return 10 in pkg/a.py and add pkg/b.py (b() returns 20) and pkg/c.py (c() returns 30)."


def _file(path, text):
    return f'Write it.\n<<<KRIYA:FILE path="{path}">>>\n{text}<<<KRIYA:END_FILE>>>\n'


REFUSED_A = 'Write it.\n<<<KRIYA:FILE path="pkg/zzz.py">>>\nX = 1\n<<<KRIYA:END_FILE>>>\n'     # names a path outside scope


@pytest.mark.parametrize("enforce", [False, True], ids=["direct", "enforce"])
def test_valid_answers_after_a_refused_one_are_carried_and_the_retry_completes(tmp_path, enforce):
    result, _events, requests, workspace = _run(
        tmp_path, {A: [REFUSED_A, _file(A, "def a():\n    return 10\n")], B: [_file(B, BASE3[B])], C: [_file(C, BASE3[C])]},
        loop_turns=[[]], compiles=[GREEN], base=BASE3, goal=GOAL3, absent=(B, C), enforce=enforce)
    assert result.get("quality_gates_passed") is True, result.get("status")
    assert requests == [A, B, C, A]                       # b.py and c.py were not generated a second time
    assert (workspace / A).read_text() == "def a():\n    return 10\n"
    assert (workspace / B).read_text() == BASE3[B] and (workspace / C).read_text() == BASE3[C]
    assert not (workspace / "pkg/zzz.py").exists()


def _carry_state(tmp_path, revision_now):
    (tmp_path / "f.py").write_text(revision_now)
    ctx = SimpleNamespace(worktree_path=str(tmp_path), workspace_path=str(tmp_path))
    state = GenerationState()
    state.attempt_number = 2
    cleared_revision = candidate_transaction._current_revision("f.py", ctx) if revision_now == "x = 1\n" else "stale"
    capability = SimpleNamespace(revision=cleared_revision, digest="cap")
    state.last_candidate_edits["f.py"] = (1, ({"search": "x = 1", "replace": "x = 2"},), cleared_revision, capability,
                                          ("the request attempt 1 sent",))
    state.edit_capability_sent["f.py"] = ("a later, different request",)
    return state, ctx, capability


def test_carried_edits_bring_back_their_own_anchor_evidence_and_only_for_the_same_bytes(tmp_path):
    state, ctx, capability = _carry_state(tmp_path, "x = 1\n")
    assert candidate_transaction.carried_sibling_edits(state, ctx, "f.py", 1) == [{"search": "x = 1", "replace": "x = 2"}]
    assert candidate_transaction._current_edit_capability(state, "f.py") is capability     # the anchor check is not waived
    assert state.edit_capability_sent["f.py"] == ("the request attempt 1 sent",)
    assert candidate_transaction.carried_sibling_edits(state, ctx, "f.py", 0) is None        # cleared in another attempt


def test_carried_edits_for_a_file_whose_bytes_changed_are_never_carried(tmp_path):
    state, ctx, _capability = _carry_state(tmp_path, "x = 1  # changed\n")
    assert candidate_transaction.carried_sibling_edits(state, ctx, "f.py", 1) is None
    assert candidate_transaction._current_edit_capability(state, "f.py") is None


def test_the_retry_asks_for_every_required_file_that_will_not_be_carried(tmp_path):
    """The retry target set and the completeness check agree: a planned file that is neither written nor carriable is
    requested again; a carriable one is not."""
    state, ctx, _capability = _carry_state(tmp_path, "x = 1\n")
    (tmp_path / "g.py").write_text("y = 1\n")
    state.pre_write_refused_attempt = 1
    ctx.architect_files = ["f.py", "g.py", "new.py"]
    assert attempt_module._required_files_not_carried(state, ctx) == ["g.py", "new.py"]
    state.candidate_contents_cleared_at["new.py"], state.last_candidate_contents["new.py"] = 1, "z = 1\n"
    assert attempt_module._required_files_not_carried(state, ctx) == ["g.py"]
    state.pre_write_refused_attempt = 0                                                     # nothing was refused pre-write
    assert attempt_module._required_files_not_carried(state, ctx) == []

"""EDIT-FIRST-ALTERNATIVES-001 (B1 replay10, 2026-11-25, MEASURED): ConfigUtils.java - an existing file the unit modifies, no
failure being repaired - was shown whole, so its capability authorized BOTH an anchored edit and the whole file; the request
offered the whole file only and Run 9's correct answer (call 20: two EDIT blocks, sha256 8a19db29...) was refused
"EDIT blocks were not offered". Both alternatives are now offered, the anchored edit first; the answer is decided by the same
response protocol. Real DeveloperAgent request assembly and parsing (only the completion is scripted)."""
import hashlib
from pathlib import Path

import pytest
from test_e13_agents_characterization import _developer, _fill

CONFIG_UTILS = "maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtils.java"
CALL20 = (Path(__file__).parent / "fixtures" / "changeset" / "run9_s2_call20_response.txt").read_text()
BOTH = ["anchored_edit", "full_file_replacement"]


async def _ask(operations, **kwargs):
    agent, _llm, recorder = _developer([CALL20])
    entries = await _fill(agent, [CONFIG_UTILS], default_operation="repair_with_full_file",
                          edit_operations={CONFIG_UTILS: operations}, **kwargs)
    return entries[0], recorder.calls[0]["system"]


@pytest.mark.asyncio
async def test_run9_call20_edit_answer_is_accepted_when_both_operations_are_authorized():
    assert hashlib.sha256(CALL20.encode()).hexdigest().startswith("8a19db293a77451c")
    entry, system = await _ask(BOTH)
    assert "ALTERNATIVE 1 of 3 - change only the lines that are wrong:" in system      # the anchored edit first
    assert "OR ALTERNATIVE 2 of 3 - replace the whole file:" in system                  # the whole file still offered
    assert system.index(f'<<<KRIYA:EDIT path="{CONFIG_UTILS}">>>') < system.index(f'<<<KRIYA:FILE path="{CONFIG_UTILS}">>>')
    assert len(entry.get("edits") or []) == 2 and entry.get("content") is None
    assert all("ConfigUtilsParser." in edit["replace"] for edit in entry["edits"])


@pytest.mark.asyncio
@pytest.mark.parametrize("operations, extra", [
    (["full_file_replacement"], {}),                                     # no anchored-edit authority: the whole file only
    (BOTH, {"prior_error_context": "ConfigUtils.java:[413,5] error"}),  # repairing a failure (anchor-failure fallback shape)
], ids=["anchored_edit_not_authorized", "repair_of_a_failure"])
async def test_the_whole_file_stays_the_only_offer_outside_the_plain_modification(operations, extra):
    entry, system = await _ask(operations, **extra)
    assert f'<<<KRIYA:EDIT path="{CONFIG_UTILS}">>>' not in system and "ALTERNATIVE" not in system
    assert not entry.get("edits")                                        # the EDIT answer is refused, never adapted

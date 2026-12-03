"""ATTRIBUTED-OWNER-CORROBORATION-001 (Scenario C rehearsal 20261203T073103Z negative; owner ruling 2026-12-03).

MEASURED: the live multi-unit plan (8 units, no requirement claims) and the sealed authority's REQ-3 refusal of the cache-returns-another-
protocol candidate (the one changed line is in src/main/resources/ignite-config.xml, owned by s4) gave
``final_authority_repair.attribute_owners`` -> ([], "") - the final gate's typed FINAL_AUTHORITY_OWNER_UNKNOWN stop, no repair possible;
the s8 verification-owner reopen tried s1, s6, s7 (dependency order) and never s4.

The correction: the ONE attribution owner (attribution.attribute_failure; its triage tier is a model's ADVISORY answer) names files; the
plan names owners; ``final_authority_repair.corroborated_owner`` accepts a named file only as an exact candidate file planned by exactly one
unit that the caller may reopen now. These are the pure decisions; the controller replays are in test_mr2_coordinator.py (final gate) and
test_verification_owner_reopen_review_and_owner_search_001.py (verification-owner order)."""
import asyncio
import json
import os

import pytest

from kriya.workflow import attribution
from kriya.workflow import final_authority_repair as far
from kriya.workflow.failure import Failure
from kriya.workflow.outcome import last_failure_export
from kriya.workflow.plan_schema import (
    ChangeKind,
    EngineeringPlan,
    ExecutionMethod,
    ExecutionRole,
    FileAction,
    PlannedFile,
    Subtask,
    VerificationMethod,
    VerificationMethodType,
)

POM, PROTOCOL = "pom.xml", "src/main/java/com/example/protocol/Protocol.java"
PARSER = "src/main/java/com/example/protocol/ProtocolParser.java"
XML = "src/main/resources/ignite-config.xml"
MAIN, DEMO = "src/main/java/com/example/Main.java", "src/main/java/com/example/ProtocolCacheDemo.java"
WITNESS = "src/main/java/com/example/WitnessInterceptor.java"
TESTS = ("src/test/java/com/example/ProtocolCacheRoundTripTest.java", "src/test/java/com/example/protocol/ProtocolParserTest.java")
# The sealed authority's output for the negative candidate (rehearsal 20261203T030502Z, the same candidate and authority): its PASSING
# REQ-1 line names ignite-config.xml by its bare name; the failing REQ-3 line names no file at all.
ORACLE_OUTPUT = (
    "candidate tests: reports=2 tests=5 failures=0 errors=0 skipped=0\nORACLE STEP PASS reports\n"
    "REQ-1 effective POM: ignite-core/ignite-spring 2.18.0, Java 17\nREQ-2 cases checked: 222\n"
    "REQ-2 hidden property test held (com.example.protocol.Protocol built by its no-argument constructor and fields; "
    "com.example.protocol.ProtocolParser instance encode/decode)\n"
    "REQ-1 node started from the application's Spring XML ignite-config.xml: Ignite 2.18.0 (Ignite bean)\n"
    "ORACLE FAIL [REQ-3] the Protocol read back from the cache protocol-cache (key Integer) differs from the original: protocolVersion=2, "
    "softwareVersion=3, dataLength=16, time=1700000005, bodyLength=16 (expected 1, 2, 15, 1700000000, 15 and the same body bytes)\n"
)


def _unit(sid, files, depends_on=(), action=FileAction.CREATE):
    return Subtask(id=sid, description=f"unit {sid}", execution_method=ExecutionMethod.MODEL, depends_on=list(depends_on),
                   planned_files=[PlannedFile(path=path, action=action) for path in files])


def scenario_c_plan():
    """The live multi-unit shape (rehearsal script.json): Main.java planned twice (s5 create, s7 modify), s8 verification-only."""
    return EngineeringPlan(plan_id="scenario-c", kind=ChangeKind.TASK, subtasks=[
        _unit("s1", [POM]), _unit("s2", [PROTOCOL], ["s1"]), _unit("s3", [PARSER], ["s2"]), _unit("s4", [XML], ["s1"]),
        _unit("s5", [MAIN, DEMO, WITNESS], ["s3", "s4"]), _unit("s6", list(TESTS), ["s5"]),
        _unit("s7", [MAIN], ["s5"], action=FileAction.MODIFY),
        Subtask(id="s8", description="run it", execution_method=ExecutionMethod.MODEL, execution_role=ExecutionRole.VERIFICATION,
                depends_on=["s1", "s6", "s7"],
                verification=[VerificationMethod(type=VerificationMethodType.TOOL, description="runs", tool_name="compile")]),
    ])


ALL = ["s1", "s2", "s3", "s4", "s5", "s6", "s7"]


@pytest.fixture
def candidate(tmp_path):
    for path in (POM, PROTOCOL, PARSER, XML, MAIN, DEMO, WITNESS, *TESTS, "README.md"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(f"// {path}\n")
    return tmp_path


def test_the_deterministic_rule_is_silent_on_the_measured_shape():
    """The pre-fix fact this slice answers (replayed from the rehearsal): no planned path in the output, no claims, seven mutating units."""
    assert far.attribute_owners(scenario_c_plan(), {"REQ-3": ORACLE_OUTPUT}) == ([], "")


def test_the_xml_file_resolves_to_s4_not_s5(candidate):
    assert far.corroborated_owner(scenario_c_plan(), [XML], ALL, str(candidate)) == ("s4", far.ATTRIBUTED_OWNER_CORROBORATED)
    assert far.corroborated_owner(scenario_c_plan(), [XML, XML], ALL, str(candidate)) == ("s4", far.ATTRIBUTED_OWNER_CORROBORATED)
    assert far.corroborated_owner(scenario_c_plan(), [DEMO, WITNESS], ALL, str(candidate)) == ("s5", far.ATTRIBUTED_OWNER_CORROBORATED)


@pytest.mark.parametrize("files, eligible, expected", [
    ([], ALL, far.ATTRIBUTED_OWNER_NO_FILES),
    (["src/main/resources/missing.xml"], ALL, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL),     # nonexistent
    (["ignite-config.xml"], ALL, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL),                  # a bare name is not the file's identity
    (["./" + XML], ALL, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL),
    (["src/main/../main/resources/ignite-config.xml"], ALL, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL),
    (["../" + XML], ALL, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL),
    (["/" + XML], ALL, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL),
    ([None], ALL, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL),
    ([XML, "src/main/resources/missing.xml"], ALL, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL),   # one bad name refuses the whole answer
    (["README.md"], ALL, far.ATTRIBUTED_OWNER_FILE_UNPLANNED),                               # in the candidate, no unit plans it
    ([MAIN], ALL, far.ATTRIBUTED_OWNER_AMBIGUOUS),                                           # s5 creates it, s7 modifies it
    ([XML, WITNESS], ALL, far.ATTRIBUTED_OWNER_AMBIGUOUS),                                   # two owners
    ([XML], ["s1", "s5", "s6", "s7"], far.ATTRIBUTED_OWNER_INELIGIBLE),                     # s4 already reopened / not completed
    ([XML], [], far.ATTRIBUTED_OWNER_INELIGIBLE),
])
def test_an_uncorroborated_or_ineligible_name_selects_nobody(candidate, files, eligible, expected):
    assert far.corroborated_owner(scenario_c_plan(), files, eligible, str(candidate)) == (None, expected)
    assert expected in far.ATTRIBUTED_OWNER_REASON_CODES


def test_a_link_leaving_the_candidate_is_not_a_candidate_file(candidate, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "ignite-config.xml"
    outside.write_text("<beans/>")
    os.remove(candidate / XML)
    os.symlink(outside, candidate / XML)
    assert far.corroborated_owner(scenario_c_plan(), [XML], ALL, str(candidate)) == (None, far.ATTRIBUTED_OWNER_FILE_NOT_CANONICAL)


def test_the_result_is_always_an_eligible_owner_or_nobody(candidate):
    plan, names = scenario_c_plan(), [POM, PROTOCOL, XML, MAIN, DEMO, "README.md", "x.java", "../x"]
    for first in names:
        for second in [None, *names]:
            files = [first] if second is None else [first, second]
            for eligible in (ALL, ["s4"], ["s2", "s3"], []):
                owner, reason = far.corroborated_owner(plan, files, eligible, str(candidate))
                assert (owner is None) != (reason == far.ATTRIBUTED_OWNER_CORROBORATED)
                assert owner is None or owner in eligible


# ------------------------------------------------------------------------------------------- the attribution owner's triage-only mode

class ScriptedTriage:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def complete(self, system_prompt, user_prompt, **_kwargs):
        self.calls.append((system_prompt, user_prompt))
        return self.answer


def _attribute(answer, known, *, silent=True):
    llm = ScriptedTriage(answer)
    failure = Failure(type=far.EARLY_ACCEPTANCE_FAILURE_TYPE, message=ORACLE_OUTPUT, raw_output=ORACLE_OUTPUT, source="final_authority")
    result = asyncio.run(attribution.attribute_failure(failure, known, 0, [], llm, lambda path: f"// {path}\n",
                                                       deterministic_tiers_silent=silent))
    return result, llm


KNOWN = sorted([POM, PROTOCOL, PARSER, XML, MAIN, DEMO, WITNESS, *TESTS])


def test_triage_only_mode_asks_the_one_triage_tier_and_returns_its_names():
    result, llm = _attribute(json.dumps({"files": [XML], "confidence": "medium", "reasoning": "timeOffset"}), KNOWN)
    assert (result.tier, result.files) == ("triage", [XML])
    (system, user), = llm.calls
    assert system == attribution._TRIAGE_SYSTEM_PROMPT and "ORACLE FAIL [REQ-3]" in user   # pylint: disable=protected-access


@pytest.mark.parametrize("answer", ["not json", json.dumps({"files": []}), json.dumps({"files": ["src/elsewhere/Other.java"]}), ""])
def test_a_silent_unparsable_or_unknown_triage_answer_names_nothing(answer):
    result, llm = _attribute(answer, KNOWN)
    assert (result.tier, result.files) == ("full_set", []) and len(llm.calls) == 1


def test_triage_only_mode_never_reads_a_passing_line_as_evidence():
    """Why the caller asks triage only: the default cascade's filename-substring tier reads the PASSING REQ-1 line's bare file name as
    evidence (judge tier) without asking anybody - for any refused requirement, whatever its cause. MEASURED: it names Protocol.java
    (from the passing REQ-2 line's class name) and ignite-config.xml (the passing REQ-1 line) - two owners from two passing lines."""
    default, llm = _attribute(json.dumps({"files": [PROTOCOL]}), KNOWN, silent=False)
    assert (default.tier, default.files, llm.calls) == ("judge", [PROTOCOL, XML], [])
    silent, llm = _attribute(json.dumps({"files": [PROTOCOL]}), KNOWN)
    assert (silent.tier, silent.files) == ("triage", [PROTOCOL]) and len(llm.calls) == 1


def test_the_unit_result_exports_only_a_narrowing_attribution():
    failure = Failure(type="run_verification", message="m", raw_output="o")
    assert last_failure_export(failure) == {"type": "run_verification", "message": "m", "raw_output": "o"}
    failure.likely_files, failure.attribution_tier = [XML], "full_set"
    assert "likely_files" not in last_failure_export(failure)
    failure.attribution_tier = "triage"
    assert last_failure_export(failure) == {"type": "run_verification", "message": "m", "raw_output": "o",
                                            "attribution_tier": "triage", "likely_files": [XML]}

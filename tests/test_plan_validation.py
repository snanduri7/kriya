"""MA6.2: PlanValidator (kriya/workflow/plan_validation.py) - first real
pytest coverage for this module."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from kriya.workflow.obligations import ObligationKind, ObligationLedger, ObligationStatus
from kriya.workflow.plan_schema import (
    AcceptanceCriterion,
    EngineeringPlan,
    ExecutionMethod,
    ExecutionRole,
    FileAction,
    GlobalInvariant,
    IntegrationRelationship,
    IntegrationRelationshipKind,
    PlannedFile,
    Subtask,
    VerificationMethod,
    VerificationMethodType,
    VerifierKind,
)
from kriya.workflow.plan_validation import canonicalize_planned_file_actions, validate_plan
from kriya.workflow.static_checks import derive_stack_contract
from kriya.workflow.triage import ChangeKind
from kriya.workflow.workflow_controller import revise_plan_for_grounded_scope_owner


def _plan(subtasks, **overrides):
    defaults = dict(plan_id="p1", kind=ChangeKind.TASK, subtasks=subtasks)
    defaults.update(overrides)
    return EngineeringPlan(**defaults)


def _model_subtask(**overrides):
    defaults = dict(id="s1", description="do a thing", execution_method=ExecutionMethod.MODEL)
    defaults.update(overrides)
    return Subtask(**defaults)


@pytest.mark.asyncio
async def test_valid_single_subtask_plan_passes(tmp_path):
    plan = _plan([_model_subtask()])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True
    assert result.errors == []


# --- Repair Guidance audit (2026-09-07, before P7) -------------------------
# Three structural checks had error text but genuinely no reason code at
# all - not merely unwired, invisible to the entire reason-code-based
# repair-guidance system until this audit gave each its own code.

@pytest.mark.asyncio
async def test_duplicate_subtask_id_reports_dedicated_reason_code(tmp_path):
    a = _model_subtask(id="s1", description="first")
    b = _model_subtask(id="s1", description="second, same id")

    result = await validate_plan(_plan([a, b]), workspace_path=str(tmp_path))

    assert result.valid is False
    assert "DUPLICATE_SUBTASK_ID" in result.reason_codes
    assert any("duplicate subtask ids" in e for e in result.errors)


@pytest.mark.asyncio
async def test_depends_on_unknown_id_reports_dedicated_reason_code(tmp_path):
    a = _model_subtask(id="s1", description="depends on a subtask that does not exist", depends_on=["s99"])

    result = await validate_plan(_plan([a]), workspace_path=str(tmp_path))

    assert result.valid is False
    assert "SUBTASK_DEPENDS_ON_UNKNOWN_ID" in result.reason_codes
    assert any("depends_on unknown subtask id" in e for e in result.errors)


@pytest.mark.asyncio
async def test_dependency_cycle_reports_dedicated_reason_code(tmp_path):
    a = _model_subtask(id="s1", description="first", depends_on=["s2"])
    b = _model_subtask(id="s2", description="second", depends_on=["s1"])

    result = await validate_plan(_plan([a, b]), workspace_path=str(tmp_path))

    assert result.valid is False
    assert "SUBTASK_DEPENDENCY_CYCLE" in result.reason_codes
    assert any("cycle" in e for e in result.errors)


@pytest.mark.asyncio
async def test_runtime_behavior_requires_an_application_runtime_owner(tmp_path):
    tests = _model_subtask(
        id="s1", description="write ordinary tests",
        planned_files=[PlannedFile(path="test_app.py", action=FileAction.CREATE)],
        verification=[VerificationMethod(
            type=VerificationMethodType.TOOL, tool_name="test",
            verifier_kind=VerifierKind.TEST, description="run safe unit tests",
        )],
    )

    result = await validate_plan(
        _plan([tests]), workspace_path=str(tmp_path),
        runtime_verification_required=True,
    )

    assert result.valid is False
    assert "APPLICATION_RUNTIME_OWNER_MISSING" in result.reason_codes


@pytest.mark.asyncio
async def test_runtime_and_test_verifiers_have_distinct_owners(tmp_path):
    tests = _model_subtask(
        id="s1", description="write safe unit tests", provides=["test_suite"],
        planned_files=[PlannedFile(path="test_app.py", action=FileAction.CREATE)],
        verification=[VerificationMethod(
            type=VerificationMethodType.TOOL, tool_name="test",
            verifier_kind=VerifierKind.TEST, description="run ordinary unit tests",
        )],
    )
    runtime = _model_subtask(
        id="s2", description="verify application process behavior",
        execution_role=ExecutionRole.VERIFICATION, planned_files=[],
        depends_on=["s1"], requires=["test_suite"],
        verification=[VerificationMethod(
            type=VerificationMethodType.JUDGMENT,
            verifier_kind=VerifierKind.APPLICATION_RUNTIME,
            requires_runtime_execution=True,
            description="observe stdout and process exit status",
        )],
    )

    result = await validate_plan(
        _plan([tests, runtime]), workspace_path=str(tmp_path),
        runtime_verification_required=True,
    )

    assert result.valid is True
    assert tests.verification[0].verifier_kind is VerifierKind.TEST
    assert runtime.verification[0].requires_application_runtime is True


@pytest.mark.asyncio
async def test_integration_provider_must_be_upstream_of_consumer(tmp_path):
    provider = _model_subtask(
        id="views", description="create views",
        planned_files=[PlannedFile(path="customers/views.py", action=FileAction.CREATE)],
    )
    early_consumer = _model_subtask(
        id="urls", description="wire urls",
        planned_files=[PlannedFile(path="customers_project/urls.py", action=FileAction.CREATE)],
    )
    relationship = IntegrationRelationship(
        id="urls-import-views", kind=IntegrationRelationshipKind.USES,
        producer_subtask_ids=["views"], consumer_subtask_ids=["urls"],
        participating_artifacts=["customers/views.py", "customers_project/urls.py"],
        relationship_statement="urls imports customers.views",
    )

    rejected = await validate_plan(
        _plan([early_consumer, provider], integration_relationships=[relationship]),
        workspace_path=str(tmp_path),
    )
    assert rejected.valid is False
    assert "PLANNED_ARTIFACT_PROVIDER_NOT_UPSTREAM" in rejected.reason_codes

    late_consumer = early_consumer.model_copy(update={"depends_on": ["views"]})
    accepted = await validate_plan(
        _plan([provider, late_consumer], integration_relationships=[relationship]),
        workspace_path=str(tmp_path),
    )
    assert accepted.valid is True


@pytest.mark.asyncio
async def test_plan_validation_enforces_authoritative_stack_contract(tmp_path):
    contract = derive_stack_contract("Build a Python Django application")
    django = _plan([_model_subtask(
        planned_files=[PlannedFile(path="customers/views.py", action=FileAction.CREATE)],
    )])
    spring = _plan([_model_subtask(
        planned_files=[PlannedFile(path="src/main/java/App.java", action=FileAction.CREATE)],
    )])

    assert (await validate_plan(
        django, workspace_path=str(tmp_path), stack_contract=contract,
    )).valid is True
    rejected = await validate_plan(
        spring, workspace_path=str(tmp_path), stack_contract=contract,
    )
    assert rejected.valid is False
    assert "AUTHORITATIVE_STACK_SUBSTITUTION" in rejected.reason_codes


# --- Verification prerequisite closure (PRV-17, 2026-09-03): a stack-
# dependent TEST/APPLICATION_RUNTIME verification consumer needs its
# language's dependency manifest established or ordered ahead of it. ---

_DJANGO_CONTRACT = derive_stack_contract(
    "Create a Python 3.12 Django application with a customers app and a /customers/health endpoint."
)


def _test_verification() -> VerificationMethod:
    return VerificationMethod(type=VerificationMethodType.TOOL, description="run tests", tool_name="test")


@pytest.mark.asyncio
async def test_stack_dependent_verification_without_any_manifest_is_rejected(tmp_path):
    """Negative plan: source files -> Django-dependent verification -> no
    dependency-manifest/provider anywhere in the plan or the real
    workspace - the exact live PRV-17 (Run 6) shape."""
    scaffold = _model_subtask(
        id="s1", description="scaffold",
        planned_files=[
            PlannedFile(path="manage.py", action=FileAction.CREATE),
            PlannedFile(path="customers/views.py", action=FileAction.CREATE),
        ],
    )
    tests = _model_subtask(
        id="s2", description="test the customers app", depends_on=["s1"],
        planned_files=[PlannedFile(path="customers/tests.py", action=FileAction.CREATE)],
        verification=[_test_verification()],
    )
    result = await validate_plan(
        _plan([scaffold, tests]), workspace_path=str(tmp_path), stack_contract=_DJANGO_CONTRACT,
    )
    assert result.valid is False
    assert "VERIFICATION_PREREQUISITE_MANIFEST_MISSING" in result.reason_codes
    assert "s2" in result.errors[0]


@pytest.mark.asyncio
async def test_stack_dependent_verification_with_prior_manifest_provider_passes(tmp_path):
    """Positive plan: dependency manifest/provider -> source files ->
    Django-dependent verification - the manifest-planning subtask is
    ordered (via depends_on) strictly before the verification consumer."""
    scaffold = _model_subtask(
        id="s1", description="scaffold and declare dependencies",
        planned_files=[
            PlannedFile(path="manage.py", action=FileAction.CREATE),
            PlannedFile(path="requirements.txt", action=FileAction.CREATE),
        ],
        provides=["project_scaffold"],
    )
    app = _model_subtask(
        id="s2", description="implement the customers app", depends_on=["s1"], requires=["project_scaffold"],
        planned_files=[PlannedFile(path="customers/views.py", action=FileAction.CREATE)],
    )
    tests = _model_subtask(
        id="s3", description="test the customers app", depends_on=["s2"],
        planned_files=[PlannedFile(path="customers/tests.py", action=FileAction.CREATE)],
        verification=[_test_verification()],
    )
    result = await validate_plan(
        _plan([scaffold, app, tests]), workspace_path=str(tmp_path), stack_contract=_DJANGO_CONTRACT,
    )
    assert result.valid is True
    assert "VERIFICATION_PREREQUISITE_MANIFEST_MISSING" not in result.reason_codes


@pytest.mark.asyncio
async def test_stack_dependent_verification_manifest_only_after_consumer_is_still_rejected(tmp_path):
    """The Planner establishing the manifest is not enough on its own - it
    must be CURRENT or PAST-ORDERED relative to the verification consumer.
    A manifest planned by a subtask that only runs AFTER the test
    consumer (FUTURE_ORDERED) does not satisfy the invariant - the
    Planner must reorder it ahead, not merely include it somewhere."""
    tests = _model_subtask(
        id="s1", description="test the customers app",
        planned_files=[
            PlannedFile(path="manage.py", action=FileAction.CREATE),
            PlannedFile(path="customers/tests.py", action=FileAction.CREATE),
        ],
        verification=[_test_verification()],
    )
    late_manifest = _model_subtask(
        id="s2", description="declare dependencies too late", depends_on=["s1"],
        planned_files=[PlannedFile(path="requirements.txt", action=FileAction.CREATE)],
    )
    result = await validate_plan(
        _plan([tests, late_manifest]), workspace_path=str(tmp_path), stack_contract=_DJANGO_CONTRACT,
    )
    assert result.valid is False
    assert "VERIFICATION_PREREQUISITE_MANIFEST_MISSING" in result.reason_codes


@pytest.mark.asyncio
async def test_stack_dependent_verification_satisfied_by_already_established_environment(tmp_path):
    """An already-established environment dependency (a real requirements.txt
    already present in the workspace - a brownfield project) satisfies the
    invariant without any NEW planned manifest at all."""
    (tmp_path / "requirements.txt").write_text("Django>=5.0\n")
    tests = _model_subtask(
        id="s1", description="test the customers app",
        planned_files=[
            PlannedFile(path="customers/views.py", action=FileAction.CREATE),
            PlannedFile(path="customers/tests.py", action=FileAction.CREATE),
        ],
        verification=[_test_verification()],
    )
    result = await validate_plan(
        _plan([tests]), workspace_path=str(tmp_path), stack_contract=_DJANGO_CONTRACT,
    )
    assert result.valid is True
    assert "VERIFICATION_PREREQUISITE_MANIFEST_MISSING" not in result.reason_codes


@pytest.mark.asyncio
async def test_ordinary_verification_with_no_named_framework_is_unaffected(tmp_path):
    """A goal naming no external framework (StackContract.frameworks empty,
    or no stack_contract supplied at all) never triggers this check -
    ordinary tests for a plain script need no dependency manifest."""
    plain_contract = derive_stack_contract("Write a Python calculator module with unit tests.")
    assert plain_contract is not None and plain_contract.frameworks == ()
    calc = _model_subtask(
        id="s1", description="write and test a calculator",
        planned_files=[
            PlannedFile(path="calculator.py", action=FileAction.CREATE),
            PlannedFile(path="test_calculator.py", action=FileAction.CREATE),
        ],
        verification=[_test_verification()],
    )
    with_contract = await validate_plan(
        _plan([calc]), workspace_path=str(tmp_path), stack_contract=plain_contract,
    )
    assert with_contract.valid is True
    without_contract = await validate_plan(_plan([calc]), workspace_path=str(tmp_path))
    assert without_contract.valid is True


def _planned_prerequisite_plan(*, artifact_requires, consumer_requires, consumer_depends_on):
    provider = _model_subtask(
        id="s1", description="provide test tooling", provides=["test_tooling"],
        planned_files=[PlannedFile(path="build.config", action=FileAction.CREATE)],
    )
    consumer = _model_subtask(
        id="s2", description="create a framework-backed verification artifact",
        depends_on=consumer_depends_on, requires=consumer_requires,
        planned_files=[PlannedFile(
            path="checks/behavior.spec", action=FileAction.CREATE,
            requires_capabilities=artifact_requires,
        )],
    )
    return _plan([consumer, provider])


@pytest.mark.asyncio
async def test_planned_artifact_prerequisite_correctly_upstream_passes(tmp_path):
    plan = _planned_prerequisite_plan(
        artifact_requires=["test_tooling"],
        consumer_requires=["test_tooling"],
        consumer_depends_on=["s1"],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True, result.errors


@pytest.mark.asyncio
async def test_planned_artifact_prerequisite_not_declared_by_consumer_is_rejected(tmp_path):
    plan = _planned_prerequisite_plan(
        artifact_requires=["test_tooling"], consumer_requires=[], consumer_depends_on=["s1"],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert "PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED" in result.reason_codes


@pytest.mark.asyncio
async def test_planned_artifact_prerequisite_provider_not_upstream_is_rejected(tmp_path):
    plan = _planned_prerequisite_plan(
        artifact_requires=["test_tooling"],
        consumer_requires=["test_tooling"],
        consumer_depends_on=[],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert "SEMANTIC_DEPENDENCY_EDGE_MISSING" in result.reason_codes


@pytest.mark.asyncio
async def test_planned_artifact_prerequisite_self_satisfied_by_sole_provider_passes(tmp_path):
    """A subtask whose own planned artifact requires_capabilities names a
    capability THIS SAME subtask is the sole provider of needs no
    `requires` edge - nothing to sequence, since the capability and its
    consumer execute together in the same subtask's own generation pass.
    Mirrors revise_plan_for_grounded_scope_owner()'s own merge predicate
    (kriya/workflow/workflow_controller.py: "if item not in failed.provides")
    - see the end-to-end merge test below for the live incident this closes."""
    subtask = _model_subtask(
        id="s1", provides=["employee_service_code"],
        planned_files=[PlannedFile(
            path="checks/behavior.spec", action=FileAction.CREATE,
            requires_capabilities=["employee_service_code"],
        )],
    )
    result = await validate_plan(_plan([subtask]), workspace_path=str(tmp_path))
    assert result.valid is True, result.errors
    assert "PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED" not in result.reason_codes


@pytest.mark.asyncio
async def test_planned_artifact_prerequisite_ambiguous_provider_is_not_self_satisfied(tmp_path):
    """The self-satisfaction exemption above must key off "this subtask is
    the SOLE provider" (capability_providers[requirement] == [st.id]), not
    a bare `requirement in st.provides` membership check - a capability
    with two providers is already a separate, real ambiguity
    (AMBIGUOUS_SUBTASK_CAPABILITY_PROVIDER) and must still ALSO be flagged
    here when the declaring subtask never put it in its own `requires`."""
    same_capability_elsewhere = _model_subtask(
        id="s2", provides=["shared_capability"],
    )
    subtask = _model_subtask(
        id="s1", provides=["shared_capability"],
        planned_files=[PlannedFile(
            path="checks/behavior.spec", action=FileAction.CREATE,
            requires_capabilities=["shared_capability"],
        )],
    )
    result = await validate_plan(
        _plan([subtask, same_capability_elsewhere]), workspace_path=str(tmp_path),
    )
    assert result.valid is False
    assert "PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED" in result.reason_codes
    assert "AMBIGUOUS_SUBTASK_CAPABILITY_PROVIDER" in result.reason_codes


def _preserved_reference_plan(*, target_owned):
    """PRV-11 preservation extension (2026-09-06, Production Validation
    P2): s1's own planned artifact declares Production.java a preserved
    reference. When target_owned is True, a second subtask also plans to
    modify that same path - a genuine plan-authoring contradiction that
    must be rejected, never silently resolved in favor of either claim."""
    subtasks = [
        _model_subtask(
            id="s1", description="test file referencing an existing dependency",
            planned_files=[PlannedFile(
                path="Test.java", action=FileAction.CREATE,
                preserved_references=["Production.java"],
            )],
        ),
    ]
    if target_owned:
        subtasks.append(_model_subtask(
            id="s2", description="also plans to modify the preserved target",
            planned_files=[PlannedFile(path="Production.java", action=FileAction.CREATE)],
        ))
    return _plan(subtasks)


@pytest.mark.asyncio
async def test_preserved_reference_to_an_unowned_target_is_not_a_conflict(tmp_path):
    plan = _preserved_reference_plan(target_owned=False)
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True, result.errors
    assert "PRESERVED_REFERENCE_CONFLICTS_WITH_OWNERSHIP" not in result.reason_codes


@pytest.mark.asyncio
async def test_preserved_reference_to_a_target_also_owned_for_modification_is_rejected(tmp_path):
    plan = _preserved_reference_plan(target_owned=True)
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert "PRESERVED_REFERENCE_CONFLICTS_WITH_OWNERSHIP" in result.reason_codes


def _p2_grounded_owner_merge_plan():
    """The exact s1/s2/s3 shape from the P2 production-validation run
    (spring-ignite-demo, 2026-09-05, run 20260905T050205Z's approved plan) -
    s1 changes EmployeeService.giveRaise, s2 updates the existing test that
    pins its old behavior, s3 is a dependent verification-only stage."""
    s1 = _model_subtask(
        id="s1", provides=["employee_service_code"],
        planned_files=[PlannedFile(
            path="src/main/java/com/example/ignite/service/EmployeeService.java",
            action=FileAction.MODIFY,
        )],
    )
    s2 = _model_subtask(
        id="s2", depends_on=["s1"], requires=["employee_service_code"],
        provides=["employee_service_tests"],
        planned_files=[PlannedFile(
            path="src/test/java/com/example/ignite/service/EmployeeServiceTest.java",
            action=FileAction.MODIFY, requires_capabilities=["employee_service_code"],
        )],
    )
    s3 = _model_subtask(
        id="s3", depends_on=["s1", "s2"],
        requires=["employee_service_code", "employee_service_tests"],
    )
    return _plan([s1, s2, s3])


@pytest.mark.asyncio
async def test_grounded_owner_merge_of_test_file_into_provider_subtask_revalidates(tmp_path):
    """Real bug found live in the P2 production-validation run (2026-09-05):
    s1's own full regression gate could never pass without updating s2's
    existing pinned test, s1 had no write authority over it, and
    revise_plan_for_grounded_scope_owner() correctly merged s2's sole
    planned_file into s1 - but the moved PlannedFile still carried its
    original requires_capabilities=["employee_service_code"], and the
    merged s1.requires correctly DROPS that same capability once s1 is its
    sole provider (revise_plan_for_grounded_scope_owner's own invariant),
    so the OLD per-file check demanded an edge that could never exist.
    The revised plan must validate cleanly - this is the actual gate the
    live run hit, not just the isolated predicate above."""
    (tmp_path / "src/main/java/com/example/ignite/service").mkdir(parents=True)
    (tmp_path / "src/test/java/com/example/ignite/service").mkdir(parents=True)
    (tmp_path / "src/main/java/com/example/ignite/service/EmployeeService.java").write_text(
        "class EmployeeService {}\n"
    )
    (tmp_path / "src/test/java/com/example/ignite/service/EmployeeServiceTest.java").write_text(
        "class EmployeeServiceTest {}\n"
    )
    plan = _p2_grounded_owner_merge_plan()

    revised = revise_plan_for_grounded_scope_owner(
        plan, "s1",
        ["src/test/java/com/example/ignite/service/EmployeeServiceTest.java"],
        str(tmp_path),
    )

    assert revised.subtask_by_id("s2") is None
    s1 = revised.subtask_by_id("s1")
    assert sorted(pf.path for pf in s1.planned_files) == [
        "src/main/java/com/example/ignite/service/EmployeeService.java",
        "src/test/java/com/example/ignite/service/EmployeeServiceTest.java",
    ]
    assert revised.subtask_by_id("s3").depends_on == ["s1"]

    result = await validate_plan(revised, workspace_path=str(tmp_path))
    assert result.valid is True, result.errors
    assert "PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED" not in result.reason_codes


@pytest.mark.asyncio
async def test_ambient_java_and_maven_requirements_are_not_subtask_capabilities(tmp_path):
    plan = _plan([_model_subtask(
        planned_files=[PlannedFile(
            path="src/App.java", action=FileAction.CREATE,
            environment_requirements=["java", "maven"],
        )],
    )])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True, result.errors
    assert "SUBTASK_REQUIREMENT_UNPROVIDED" not in result.reason_codes
    assert "PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED" not in result.reason_codes


@pytest.mark.asyncio
async def test_maven_manifest_owner_is_resolved_into_structured_prerequisite_evidence(tmp_path):
    provider = _model_subtask(
        id="s1", provides=["maven_test_dependencies", "app_main_class", "app_test_class"],
        planned_files=[PlannedFile(path="pom.xml", action=FileAction.CREATE)],
    )
    consumer = _model_subtask(
        id="s2", depends_on=[], requires=[],
        planned_files=[PlannedFile(
            path="src/test/AppTest.java", action=FileAction.CREATE,
            environment_requirements=["java", "maven"],
        )],
    )
    result = await validate_plan(_plan([provider, consumer]), workspace_path=str(tmp_path))
    assert result.valid is False
    assert result.evidence == [{
        "consumer_subtask": "s2",
        "consumer_file": "src/test/AppTest.java",
        "prerequisite_capability": "maven_test_dependencies",
        "provider_subtask": "s1",
        "provider_file": "pom.xml",
        "missing_requires_edge": True,
        "missing_depends_on_edge": True,
    }]


@pytest.mark.asyncio
async def test_authoritative_validation_rejects_model_subtask_without_planned_files(tmp_path):
    plan = _plan([_model_subtask()])
    result = await validate_plan(
        plan, workspace_path=str(tmp_path), require_model_planned_files=True,
    )
    assert result.valid is False
    assert any("declares no planned_files" in error for error in result.errors)
    assert result.reason_codes == ["MODEL_SUBTASK_MISSING_PLANNED_FILES"]


@pytest.mark.asyncio
async def test_authoritative_validation_exempts_verification_role_from_missing_planned_files(tmp_path):
    """Regression test for PRV-05 (2026-08-28): a genuine, non-mutating
    regression-verification subtask (execution_role=verification) has zero
    planned_files by construction - this must NOT trip the same rule that
    catches a genuinely unbounded IMPLEMENTATION-role subtask. See
    ExecutionRole's own docstring (plan_schema.py) for the full incident:
    the Planner's identical s4 subtask was rejected 3 attempts running,
    because enforce mode had no legal shape for what it was correctly
    trying to express."""
    subtask = _model_subtask(
        execution_role=ExecutionRole.VERIFICATION,
        verification=[VerificationMethod(
            type=VerificationMethodType.TOOL, description="run tests",
            tool_name="test", verifier_kind=VerifierKind.TEST,
        )],
    )
    plan = _plan([subtask])
    result = await validate_plan(
        plan, workspace_path=str(tmp_path), require_model_planned_files=True,
    )
    assert result.valid is True
    assert "MODEL_SUBTASK_MISSING_PLANNED_FILES" not in result.reason_codes


@pytest.mark.asyncio
async def test_legacy_validation_keeps_empty_model_scope_backward_compatible(tmp_path):
    plan = _plan([_model_subtask()])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


# --- VERIFICATION_EVIDENCE_PATH_MISSING (PRV-11, 2026-08-30) ---
# A live incident proved the Planner can emit a verification requirement
# (type=judgment, tool_name=None, requires_runtime_execution=false) that no
# execution mechanism Kriya has can ever produce evidence for - the plan
# still passed candidate gates (nothing failed - nothing ran) and only then
# unconditionally failed pre-apply with REQUIRED VERIFICATION UNRESOLVED.
# These tests confirm validate_plan() now catches the same defect before
# execution starts, without inferring intent from English wording.

def _verification_only_subtask(verification, **overrides):
    defaults = dict(
        id="s4", description="execute the application and verify its output",
        execution_method=ExecutionMethod.MODEL, execution_role=ExecutionRole.VERIFICATION,
        planned_files=[], verification=verification,
    )
    defaults.update(overrides)
    return Subtask(**defaults)


@pytest.mark.asyncio
async def test_verification_only_application_runtime_passes_validation(tmp_path):
    # The request in this scenario requires runtime evidence (PLAN-VERIFICATION-SCOPE-001).
    subtask = _verification_only_subtask([VerificationMethod(
        type=VerificationMethodType.JUDGMENT,
        description="verify the application output shows transformed customer name in uppercase",
        verifier_kind=VerifierKind.APPLICATION_RUNTIME, requires_runtime_execution=True,
    )])
    plan = _plan([subtask])
    result = await validate_plan(plan, workspace_path=str(tmp_path), require_model_planned_files=True,
                                 runtime_verification_required=True)
    assert result.valid is True
    assert "VERIFICATION_EVIDENCE_PATH_MISSING" not in result.reason_codes


@pytest.mark.asyncio
async def test_verification_only_compile_tool_passes_validation(tmp_path):
    subtask = _verification_only_subtask([VerificationMethod(
        type=VerificationMethodType.TOOL, description="compiles", tool_name="compile",
    )])
    plan = _plan([subtask])
    result = await validate_plan(plan, workspace_path=str(tmp_path), require_model_planned_files=True)
    assert result.valid is True
    assert "VERIFICATION_EVIDENCE_PATH_MISSING" not in result.reason_codes


@pytest.mark.asyncio
async def test_verification_only_judgment_no_runtime_no_tool_is_rejected(tmp_path):
    """The exact PRV-11 live shape: verifier_kind=judgment,
    requires_runtime_execution=false, tool_name=None."""
    subtask = _verification_only_subtask([VerificationMethod(
        type=VerificationMethodType.JUDGMENT,
        description="Verify that the application output shows transformed customer name in uppercase",
    )])
    plan = _plan([subtask])
    result = await validate_plan(plan, workspace_path=str(tmp_path), require_model_planned_files=True)
    assert result.valid is False
    assert "VERIFICATION_EVIDENCE_PATH_MISSING" in result.reason_codes
    error = next(e for e in result.errors if "transformed customer name" in e)
    assert "subtask 's4'" in error
    assert "verifier_kind='judgment'" in error
    assert "requires_runtime_execution=False" in error
    assert "tool_name=None" in error


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["compile", "test"])
async def test_a_named_compile_or_test_verifier_written_as_judgment_is_its_one_executable_check(tmp_path, kind):
    """PLAN-VERIFIER-CANONICAL-001 (owner GO 0.0.26): the sealed s9 check of live 20261211T170709-65161015, attempts 0 and 1 (refused
    VERIFICATION_EVIDENCE_PATH_MISSING; attempt 2 wrote the same check as type=tool/tool_name=compile). verifier_kind compile/test names
    Kriya's own gate: it becomes exactly that gate - an obligation to run, never a verified result. Beside it, the controls stay refused:
    a judgment with no kind, and a runtime judgment keeps its runtime obligation (compilation never stands in for running the app)."""
    sealed = {"type": "judgment", "description": "Verify that MainApplication.java compiles without errors.", "tool_name": None,
              "verifier_kind": kind, "requires_runtime_execution": False}
    vm = VerificationMethod(**sealed)
    assert (vm.type, vm.tool_name, vm.verifier_kind.value, vm.requires_runtime_execution) == (VerificationMethodType.TOOL, kind, kind, False)
    result = await validate_plan(_plan([_verification_only_subtask([vm])]), workspace_path=str(tmp_path), require_model_planned_files=True)
    assert "VERIFICATION_EVIDENCE_PATH_MISSING" not in result.reason_codes

    unkinded = VerificationMethod(type=VerificationMethodType.JUDGMENT, description="Verify that the output is uppercase")
    result = await validate_plan(_plan([_verification_only_subtask([vm, unkinded])]), workspace_path=str(tmp_path), require_model_planned_files=True)
    assert unkinded.type is VerificationMethodType.JUDGMENT and "VERIFICATION_EVIDENCE_PATH_MISSING" in result.reason_codes

    runtime = VerificationMethod(**{**sealed, "requires_runtime_execution": True})
    assert (runtime.type, runtime.tool_name, runtime.requires_runtime_execution) == (VerificationMethodType.JUDGMENT, None, True)


@pytest.mark.asyncio
async def test_mixed_compile_and_unresolved_judgment_still_rejected(tmp_path):
    """One executable-and-passing verifier on a subtask must not mask a
    sibling, genuinely unexecutable requirement on the SAME subtask - this
    is exactly the s3 shape from the underlying PRV-11 incident (a real
    pom.xml fix discarded alongside an unrelated unresolved requirement),
    reproduced here at the plan-validation layer."""
    subtask = _verification_only_subtask([
        VerificationMethod(type=VerificationMethodType.TOOL, description="compiles", tool_name="compile"),
        VerificationMethod(
            type=VerificationMethodType.JUDGMENT,
            description="Verify that the application output shows transformed customer name in uppercase",
        ),
    ])
    plan = _plan([subtask])
    result = await validate_plan(plan, workspace_path=str(tmp_path), require_model_planned_files=True)
    assert result.valid is False
    assert "VERIFICATION_EVIDENCE_PATH_MISSING" in result.reason_codes
    assert not any("compiles" in e for e in result.errors)


@pytest.mark.asyncio
async def test_application_runtime_runtime_omitted_self_heals_and_validation_passes(tmp_path):
    """requires_runtime_execution omitted (defaults False) with
    verifier_kind=application_runtime - VerificationMethod's own pairing
    self-heal (plan_schema.py) must flip it to True BEFORE validate_plan
    ever sees it, so this is valid, not rejected. The request requires runtime
    evidence (PLAN-VERIFICATION-SCOPE-001)."""
    subtask = _verification_only_subtask([VerificationMethod(
        type=VerificationMethodType.JUDGMENT,
        description="run the application and observe uppercase output",
        verifier_kind=VerifierKind.APPLICATION_RUNTIME,
    )])
    assert subtask.verification[0].requires_runtime_execution is True
    plan = _plan([subtask])
    result = await validate_plan(plan, workspace_path=str(tmp_path), require_model_planned_files=True,
                                 runtime_verification_required=True)
    assert result.valid is True


@pytest.mark.asyncio
async def test_acceptance_criterion_judgment_entry_is_not_a_terminal_verification_requirement(tmp_path):
    """A plan-level AcceptanceCriterion with method=judgment (the Reviewer's
    own holistic grading surface, never routed through
    _build_required_verification_evidence) must NOT be swept into this
    check - it is not a Subtask.verification entry and has no verifier_kind/
    requires_runtime_execution fields to even evaluate. Only an ordinary
    implementation subtask's OWN verification list is in scope."""
    subtask = _model_subtask(
        planned_files=[PlannedFile(path="a.txt", action=FileAction.CREATE)],
        acceptance_criteria_ids=["ac1"],
        # The measured live shape: a judgment criterion beside a real
        # compile verifier (PLAN-EXECUTABILITY-001 refuses a mutation unit
        # with no verifier at all).
        verification=[VerificationMethod(type=VerificationMethodType.TOOL, description="compiles",
                                         tool_name="compile")],
    )
    plan = _plan(
        [subtask],
        acceptance_criteria=[AcceptanceCriterion(id="ac1", description="reads well", method=VerificationMethodType.JUDGMENT)],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path), require_model_planned_files=True)
    assert result.valid is True
    assert "VERIFICATION_EVIDENCE_PATH_MISSING" not in result.reason_codes


@pytest.mark.asyncio
async def test_evidence_path_check_not_enforced_without_require_model_planned_files(tmp_path):
    """Scoped the same way as the sibling model_subtask_unscoped check it
    sits beside - a caller not opting into authoritative enforcement (e.g.
    WorkflowController's shadow-mode validation) is unaffected."""
    subtask = _verification_only_subtask([VerificationMethod(
        type=VerificationMethodType.JUDGMENT,
        description="Verify that the application output shows transformed customer name in uppercase",
    )])
    plan = _plan([subtask])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_repaired_verification_requirement_converts_to_executable_and_validation_passes(tmp_path):
    """Simulates a PLAN_REPAIR round: the Planner's corrected redraft
    converts the previously-unexecutable requirement to
    verifier_kind=application_runtime, and the corrected plan is accepted. The
    request requires runtime evidence (PLAN-VERIFICATION-SCOPE-001)."""
    broken_subtask = _verification_only_subtask([VerificationMethod(
        type=VerificationMethodType.JUDGMENT,
        description="Verify that the application output shows transformed customer name in uppercase",
    )])
    broken_plan = _plan([broken_subtask])
    first = await validate_plan(broken_plan, workspace_path=str(tmp_path), require_model_planned_files=True,
                                 runtime_verification_required=True)
    assert first.valid is False
    assert "VERIFICATION_EVIDENCE_PATH_MISSING" in first.reason_codes

    repaired_subtask = _verification_only_subtask([VerificationMethod(
        type=VerificationMethodType.JUDGMENT,
        description="Verify that the application output shows transformed customer name in uppercase",
        verifier_kind=VerifierKind.APPLICATION_RUNTIME, requires_runtime_execution=True,
    )])
    repaired_plan = _plan([repaired_subtask])
    second = await validate_plan(repaired_plan, workspace_path=str(tmp_path), require_model_planned_files=True,
                                 runtime_verification_required=True)
    assert second.valid is True


@pytest.mark.asyncio
async def test_semantic_requirement_requires_provider_dependency_edge(tmp_path):
    provider = _model_subtask(
        id="build", planned_files=[PlannedFile(path="pom.xml", action=FileAction.CREATE)],
    ).model_copy(update={
        "provides": ["build.dependencies.ready"],
        "relevant_global_invariant_ids": ["gi1"],
    })
    consumer = _model_subtask(
        id="app", planned_files=[PlannedFile(path="App.java", action=FileAction.CREATE)],
    ).model_copy(update={
        "requires": ["build.dependencies.ready"],
        "relevant_global_invariant_ids": ["gi1"],
    })
    plan = _plan([provider, consumer]).model_copy(update={
        "global_invariants": [GlobalInvariant(id="gi1", statement="required platform dependencies are resolved")],
    })

    result = await validate_plan(
        plan, workspace_path=str(tmp_path), require_semantic_contracts=True,
    )

    assert result.valid is False
    assert "SEMANTIC_DEPENDENCY_EDGE_MISSING" in result.reason_codes


@pytest.mark.asyncio
async def test_semantic_requirement_accepts_unique_provider_with_dependency_edge(tmp_path):
    provider = _model_subtask(
        id="config", planned_files=[PlannedFile(path="config.xml", action=FileAction.CREATE)],
    ).model_copy(update={
        "provides": ["runtime.config.ready"],
        "relevant_global_invariant_ids": ["gi1"],
    })
    consumer = _model_subtask(
        id="app", planned_files=[PlannedFile(path="App.java", action=FileAction.CREATE)],
    ).model_copy(update={
        "requires": ["runtime.config.ready"], "depends_on": ["config"],
        "relevant_global_invariant_ids": ["gi1"],
    })
    plan = _plan([provider, consumer]).model_copy(update={
        "global_invariants": [GlobalInvariant(id="gi1", statement="runtime configuration is externally defined")],
    })

    result = await validate_plan(
        plan, workspace_path=str(tmp_path), require_semantic_contracts=True,
    )

    assert result.valid is True


# --- global invariant referential integrity (PRV-06, 2026-08-28) ---

@pytest.mark.asyncio
async def test_subtask_referencing_unknown_global_invariant_id_is_an_error(tmp_path):
    subtask = _model_subtask(
        id="s1", planned_files=[PlannedFile(path="a.py", action=FileAction.CREATE)],
    ).model_copy(update={"relevant_global_invariant_ids": ["gi_ghost"]})
    plan = _plan([subtask]).model_copy(update={
        "global_invariants": [GlobalInvariant(id="gi1", statement="a real invariant")],
    })

    result = await validate_plan(plan, workspace_path=str(tmp_path))

    assert result.valid is False
    assert result.reason_codes == ["UNKNOWN_GLOBAL_INVARIANT"]
    assert any(
        "gi_ghost" in e and "declared ids are" in e and "gi1" in e for e in result.errors
    )


@pytest.mark.asyncio
async def test_compound_global_invariant_referenced_by_multiple_subtasks_is_valid(tmp_path):
    """Regression test for PRV-06 (2026-08-28): a compound invariant
    ("retrieve the value from that service and print it") legitimately
    decomposes across two subtasks that each only implement HALF of it.
    Before ids existed, each subtask's paraphrased sub-clause could never
    exactly match the compound top-level string, so this exact shape
    non-convergently failed two full bounded repair rounds live. By id,
    both subtasks simply reference the SAME whole invariant - no
    paraphrase, no partial statement, no repair needed."""
    compound = GlobalInvariant(
        id="gi_retrieve_print",
        statement="The application must retrieve the value from that service and print it.",
    )
    retrieve_subtask = _model_subtask(
        id="s2", planned_files=[PlannedFile(path="Service.java", action=FileAction.CREATE)],
    ).model_copy(update={
        "provides": ["svc"], "relevant_global_invariant_ids": ["gi_retrieve_print"],
    })
    print_subtask = _model_subtask(
        id="s3", depends_on=["s2"],
        planned_files=[PlannedFile(path="Main.java", action=FileAction.CREATE)],
    ).model_copy(update={
        "requires": ["svc"], "relevant_global_invariant_ids": ["gi_retrieve_print"],
    })
    plan = _plan([retrieve_subtask, print_subtask]).model_copy(update={
        "global_invariants": [compound],
    })

    result = await validate_plan(
        plan, workspace_path=str(tmp_path), require_semantic_contracts=True,
    )

    assert result.valid is True
    assert "UNKNOWN_GLOBAL_INVARIANT" not in result.reason_codes


@pytest.mark.asyncio
async def test_subtask_with_no_relevant_global_invariants_still_flagged_missing(tmp_path):
    # SUBTASK_GLOBAL_INVARIANTS_MISSING only projects across a real
    # multi-subtask plan (validate_plan's own require_semantic_contracts
    # branch is gated on len(plan.subtasks) > 1) - a single-subtask plan
    # has nothing to "project" invariants across.
    covered = _model_subtask(
        id="s1", planned_files=[PlannedFile(path="a.py", action=FileAction.CREATE)],
    ).model_copy(update={"relevant_global_invariant_ids": ["gi1"]})
    uncovered = _model_subtask(
        id="s2", depends_on=["s1"], planned_files=[PlannedFile(path="b.py", action=FileAction.CREATE)],
    )
    plan = _plan([covered, uncovered]).model_copy(update={
        "global_invariants": [GlobalInvariant(id="gi1", statement="a real invariant")],
    })

    result = await validate_plan(
        plan, workspace_path=str(tmp_path), require_semantic_contracts=True,
    )

    assert result.valid is False
    assert "SUBTASK_GLOBAL_INVARIANTS_MISSING" in result.reason_codes


@pytest.mark.asyncio
async def test_invariant_reference_obligation_recorded_violated_then_satisfied(tmp_path):
    """MA8 binding for global invariant references (PRV-06, 2026-08-28):
    an unknown-id reference is recorded VIOLATED with the subtask as owner;
    once the repair swaps in a declared id, the SAME obligation id flips to
    SATISFIED and relevant_for_preservation surfaces it (unconditionally,
    per its PRV-11 2026-08-31 update - every currently-SATISFIED
    PLAN_STRUCTURAL_VALIDITY obligation is preserve-worthy, not just ones
    correlated to something still violated), so the next repair prompt is
    told to keep it. This is the same regression-prevention mechanism
    already proven for planned-file metadata (run #8), now covering
    invariant references too."""
    gi = GlobalInvariant(id="gi1", statement="a real invariant")
    bad = _model_subtask(
        id="s1", planned_files=[PlannedFile(path="a.py", action=FileAction.CREATE)],
    ).model_copy(update={"relevant_global_invariant_ids": ["gi_ghost"]})
    good = _model_subtask(
        id="s1", planned_files=[PlannedFile(path="a.py", action=FileAction.CREATE)],
    ).model_copy(update={"relevant_global_invariant_ids": ["gi1"]})

    ledger = ObligationLedger()
    await validate_plan(
        _plan([bad]).model_copy(update={"global_invariants": [gi]}),
        workspace_path=str(tmp_path), obligation_ledger=ledger, revision=0,
    )
    assert ledger.current("plan.subtask.s1.invariant_ref.gi_ghost").status == ObligationStatus.VIOLATED
    assert ledger.current("plan.subtask.s1.invariant_ref.gi_ghost").owner_subtask_id == "s1"

    result = await validate_plan(
        _plan([good]).model_copy(update={"global_invariants": [gi]}),
        workspace_path=str(tmp_path), obligation_ledger=ledger, revision=1,
    )
    assert result.valid is True
    satisfied = ledger.current("plan.subtask.s1.invariant_ref.gi1")
    assert satisfied.status == ObligationStatus.SATISFIED

    # Same must_preserve computation workflow_controller.py's real repair
    # loop uses - unconditional on `kind` since PRV-11 (2026-08-31): every
    # currently-SATISFIED PLAN_STRUCTURAL_VALIDITY obligation is
    # preserve-worthy, so the newly-satisfied "gi1" reference surfaces
    # regardless of what else is (or isn't) currently violated.
    preserved = ledger.relevant_for_preservation(ObligationKind.PLAN_STRUCTURAL_VALIDITY)
    assert satisfied.id in {rec.id for rec in preserved}


@pytest.mark.asyncio
async def test_planned_file_has_exactly_one_owner(tmp_path):
    first = _model_subtask(
        id="s1", planned_files=[PlannedFile(path="shared.json", action=FileAction.CREATE)],
    )
    second = _model_subtask(
        id="s2", planned_files=[PlannedFile(path="shared.json", action=FileAction.CREATE)],
    )
    result = await validate_plan(_plan([first, second]), workspace_path=str(tmp_path))
    assert result.valid is False
    assert "AMBIGUOUS_PLANNED_FILE_OWNERSHIP" in result.reason_codes


@pytest.mark.asyncio
async def test_planned_file_with_dependency_ordered_co_owners_is_not_ambiguous(tmp_path):
    """Regression test for PRV-05 (2026-08-28 rerun): a real dependency-
    migration plan had two STRICTLY SEQUENTIAL stages both legitimately
    declare the same file (an early "identify usages" stage, then a later
    "migrate to the new API" stage depending on it transitively through the
    chain in between) - genuinely safe, since the later stage can only ever
    run after the earlier one's output already exists. Must NOT be flagged
    the same way as two independent/parallel subtasks racing to write the
    same path (see test_planned_file_has_exactly_one_owner above, which
    stays ambiguous - no dependency relationship between its two owners)."""
    (tmp_path / "shared.json").write_text("{}")
    first = _model_subtask(
        id="s1", planned_files=[PlannedFile(path="shared.json", action=FileAction.MODIFY)],
    )
    middle = _model_subtask(
        id="s2", depends_on=["s1"], planned_files=[PlannedFile(path="other.txt", action=FileAction.CREATE)],
    )
    last = _model_subtask(
        id="s3", depends_on=["s2"], planned_files=[PlannedFile(path="shared.json", action=FileAction.MODIFY)],
    )
    result = await validate_plan(_plan([first, middle, last]), workspace_path=str(tmp_path))
    assert result.valid is True
    assert "AMBIGUOUS_PLANNED_FILE_OWNERSHIP" not in result.reason_codes


@pytest.mark.asyncio
async def test_planned_file_with_only_partially_ordered_co_owners_is_still_ambiguous(tmp_path):
    """Three co-owners where two are dependency-ordered but the third has
    NO relationship to either - the set as a whole is still not a single
    unambiguous sequence, so this must stay rejected."""
    (tmp_path / "shared.json").write_text("{}")
    first = _model_subtask(
        id="s1", planned_files=[PlannedFile(path="shared.json", action=FileAction.MODIFY)],
    )
    last = _model_subtask(
        id="s2", depends_on=["s1"], planned_files=[PlannedFile(path="shared.json", action=FileAction.MODIFY)],
    )
    unrelated = _model_subtask(
        id="s3", planned_files=[PlannedFile(path="shared.json", action=FileAction.MODIFY)],
    )
    result = await validate_plan(_plan([first, last, unrelated]), workspace_path=str(tmp_path))
    assert result.valid is False
    assert "AMBIGUOUS_PLANNED_FILE_OWNERSHIP" in result.reason_codes


@pytest.mark.asyncio
async def test_unknown_depends_on_reference_is_an_error(tmp_path):
    plan = _plan([_model_subtask(id="s1", depends_on=["ghost"])])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert any("unknown subtask id" in e for e in result.errors)


@pytest.mark.asyncio
async def test_dependency_cycle_is_detected():
    """EngineeringPlan itself allows constructing this (each subtask only
    forbids depending on ITSELF) - the cycle across two subtasks is exactly
    what validate_plan's _acyclic check exists to catch."""
    plan = EngineeringPlan(
        plan_id="p1", kind=ChangeKind.TASK,
        subtasks=[
            _model_subtask(id="s1", depends_on=["s2"]),
            _model_subtask(id="s2", depends_on=["s1"]),
        ],
    )
    result = await validate_plan(plan, workspace_path="/tmp")
    assert result.valid is False
    assert any("cycle" in e for e in result.errors)


@pytest.mark.asyncio
async def test_acyclic_diamond_dependency_graph_passes(tmp_path):
    plan = EngineeringPlan(
        plan_id="p1", kind=ChangeKind.TASK,
        subtasks=[
            _model_subtask(id="s1"),
            _model_subtask(id="s2", depends_on=["s1"]),
            _model_subtask(id="s3", depends_on=["s1"]),
            _model_subtask(id="s4", depends_on=["s2", "s3"]),
        ],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_modify_action_on_a_nonexistent_file_is_an_error(tmp_path):
    plan = _plan([
        _model_subtask(planned_files=[PlannedFile(path="missing.py", action=FileAction.MODIFY)]),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert any("does not exist" in e for e in result.errors)


@pytest.mark.asyncio
async def test_create_action_on_a_nonexistent_file_is_fine(tmp_path):
    plan = _plan([
        _model_subtask(planned_files=[PlannedFile(path="new_file.py", action=FileAction.CREATE)]),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_modify_action_on_an_existing_file_is_fine(tmp_path):
    (tmp_path / "existing.py").write_text("x = 1")
    plan = _plan([
        _model_subtask(planned_files=[PlannedFile(path="existing.py", action=FileAction.MODIFY)]),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_uncovered_acceptance_criterion_is_an_error(tmp_path):
    plan = _plan(
        [_model_subtask(acceptance_criteria_ids=[])],
        acceptance_criteria=[AcceptanceCriterion(id="ac1", description="works")],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert any("not covered by any subtask" in e for e in result.errors)


@pytest.mark.asyncio
async def test_subtask_referencing_unknown_acceptance_criterion_is_an_error(tmp_path):
    plan = _plan([_model_subtask(acceptance_criteria_ids=["ghost-ac"])])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert any("unknown acceptance_criteria id" in e for e in result.errors)


@pytest.mark.asyncio
async def test_covered_acceptance_criterion_passes(tmp_path):
    plan = _plan(
        [_model_subtask(acceptance_criteria_ids=["ac1"])],
        acceptance_criteria=[AcceptanceCriterion(id="ac1", description="works")],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_enhancement_plan_requires_extension_points(tmp_path):
    # a NON-empty workspace (real established content) - the case the
    # extension_points requirement is actually meant to protect
    (tmp_path / "Existing.java").write_text("class Existing {}")
    plan = _plan([_model_subtask()], kind=ChangeKind.ENHANCEMENT, extension_points=[])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert any("extension_points" in e for e in result.errors)


@pytest.mark.asyncio
async def test_milestone_plan_requires_extension_points(tmp_path):
    (tmp_path / "Existing.java").write_text("class Existing {}")
    plan = _plan([_model_subtask()], kind=ChangeKind.MILESTONE, extension_points=[])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert any("extension_points" in e for e in result.errors)
    assert "EXTENSION_POINT_REQUIRED" in result.reason_codes


@pytest.mark.asyncio
async def test_milestone_plan_on_a_genuinely_empty_workspace_does_not_require_extension_points(tmp_path):
    """MA7.8 fix (2026-08-24, real live-validation finding,
    protocol_encoder_java): a workspace with zero established content has
    no real insertion point ANY plan could name - requiring
    extension_points there was asking for something that structurally
    cannot exist yet, not a justification the Planner failed to give."""
    plan = _plan([_model_subtask()], kind=ChangeKind.MILESTONE, extension_points=[])
    result = await validate_plan(plan, workspace_path=str(tmp_path))  # tmp_path is empty
    assert result.valid is True


@pytest.mark.asyncio
async def test_enhancement_plan_on_a_genuinely_empty_workspace_does_not_require_extension_points(tmp_path):
    plan = _plan([_model_subtask()], kind=ChangeKind.ENHANCEMENT, extension_points=[])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_milestone_plan_resuming_own_established_progress_does_not_require_extension_points(tmp_path):
    """Real live-validation finding, 2026-08-24, protocol_encoder_java: a
    resumed enforce-mode run's fresh re-plan correctly triggered this
    check (the workspace is no longer empty - subtask s1 already wrote a
    real file), but the Planner wasn't prompted about continuation and
    didn't supply extension_points. That validation failure sent the
    resumed run down the legacy whole-goal fallback, which regenerated and
    broke s1's already-working file. The caller (WorkflowController) now
    tells validate_plan the established content is its OWN prior subtask
    output for this same resumed goal, not foreign existing work."""
    (tmp_path / "Protocol.java").write_text("class Protocol {}")
    plan = _plan([_model_subtask()], kind=ChangeKind.MILESTONE, extension_points=[])
    result = await validate_plan(plan, workspace_path=str(tmp_path), resuming_own_established_progress=True)
    assert result.valid is True


@pytest.mark.asyncio
async def test_milestone_plan_not_resuming_still_requires_extension_points_on_non_empty_workspace(tmp_path):
    """The exemption is real and scoped - a plain (non-resume) run against
    a non-empty workspace must still require a real justification;
    resuming_own_established_progress defaults False."""
    (tmp_path / "Existing.java").write_text("class Existing {}")
    plan = _plan([_model_subtask()], kind=ChangeKind.MILESTONE, extension_points=[])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False


@pytest.mark.asyncio
async def test_milestone_plan_with_real_extension_points_is_valid_even_on_a_non_empty_workspace(tmp_path):
    (tmp_path / "Existing.java").write_text("class Existing {}")
    plan = _plan([_model_subtask()], kind=ChangeKind.MILESTONE, extension_points=["Existing.java#method"])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_task_plan_does_not_require_extension_points(tmp_path):
    plan = _plan([_model_subtask()], kind=ChangeKind.TASK, extension_points=[])
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_refactor_plan_requires_refactor_baseline(tmp_path):
    plan = _plan([_model_subtask()], kind=ChangeKind.REFACTOR, refactor_baseline=None)
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert any("refactor_baseline" in e for e in result.errors)


@pytest.mark.asyncio
async def test_refactor_plan_with_baseline_passes(tmp_path):
    plan = _plan([_model_subtask()], kind=ChangeKind.REFACTOR, refactor_baseline="abc123")
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is True


@pytest.mark.asyncio
async def test_unregistered_tool_name_on_subtask_is_rejected(tmp_path):
    plan = _plan([
        Subtask(id="s1", description="lint", execution_method=ExecutionMethod.TOOL, tool_name="nonexistent_tool"),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path), available_tool_names=["filesystem", "git"])
    assert result.valid is False
    assert any("unregistered tool_name" in e for e in result.errors)


@pytest.mark.asyncio
async def test_registered_tool_name_on_subtask_passes(tmp_path):
    plan = _plan([
        Subtask(id="s1", description="lint", execution_method=ExecutionMethod.TOOL, tool_name="filesystem"),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path), available_tool_names=["filesystem", "git"])
    assert result.valid is True


@pytest.mark.asyncio
async def test_available_tool_names_none_skips_tool_registry_check_entirely(tmp_path):
    plan = _plan([
        Subtask(id="s1", description="lint", execution_method=ExecutionMethod.TOOL, tool_name="nonexistent_tool"),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path), available_tool_names=None)
    assert result.valid is True


@pytest.mark.asyncio
async def test_unregistered_tool_name_in_verification_method_is_rejected(tmp_path):
    plan = _plan([
        _model_subtask(verification=[
            VerificationMethod(type=VerificationMethodType.TOOL, description="check", tool_name="ghost_tool"),
        ]),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path), available_tool_names=["filesystem"])
    assert result.valid is False
    assert any("verification references unregistered tool_name" in e for e in result.errors)


@pytest.mark.asyncio
async def test_unregistered_tool_name_in_acceptance_criterion_is_rejected(tmp_path):
    plan = _plan(
        [_model_subtask(acceptance_criteria_ids=["ac1"])],
        acceptance_criteria=[
            AcceptanceCriterion(id="ac1", description="compiles", method=VerificationMethodType.TOOL, tool_name="ghost_tool"),
        ],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path), available_tool_names=["filesystem"])
    assert result.valid is False
    assert any("acceptance criterion 'ac1' references unregistered tool_name" in e for e in result.errors)


@pytest.mark.asyncio
async def test_planned_file_outside_supplied_context_is_rejected(tmp_path):
    plan = _plan([
        _model_subtask(planned_files=[PlannedFile(path="new.py", action=FileAction.CREATE)]),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path), context_files=["other.py"])
    assert result.valid is False
    assert any("outside the supplied context package" in e for e in result.errors)


@pytest.mark.asyncio
async def test_planned_file_inside_supplied_context_passes(tmp_path):
    plan = _plan([
        _model_subtask(planned_files=[PlannedFile(path="new.py", action=FileAction.CREATE)]),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path), context_files=["new.py", "other.py"])
    assert result.valid is True


@pytest.mark.asyncio
async def test_context_files_none_skips_that_check_entirely(tmp_path):
    plan = _plan([
        _model_subtask(planned_files=[PlannedFile(path="new.py", action=FileAction.CREATE)]),
    ])
    result = await validate_plan(plan, workspace_path=str(tmp_path), context_files=None)
    assert result.valid is True


@pytest.mark.asyncio
async def test_duplicate_subtask_ids_are_rejected(tmp_path):
    plan = EngineeringPlan(
        plan_id="p1", kind=ChangeKind.TASK,
        subtasks=[_model_subtask(id="s1"), _model_subtask(id="s1")],
    )
    result = await validate_plan(plan, workspace_path=str(tmp_path))
    assert result.valid is False
    assert any("duplicate subtask ids" in e for e in result.errors)


@pytest.mark.asyncio
async def test_risk_recomputation_skipped_when_route_and_triage_service_not_both_supplied(tmp_path):
    plan = _plan([_model_subtask()])
    result = await validate_plan(plan, workspace_path=str(tmp_path), route=MagicMock())
    assert result.escalated_route is None


@pytest.mark.asyncio
async def test_risk_recomputation_calls_triage_service_with_real_touched_files(tmp_path):
    plan = _plan([
        _model_subtask(planned_files=[PlannedFile(path="a.py", action=FileAction.CREATE)]),
    ])
    route = MagicMock()
    escalated = MagicMock()
    triage_service = MagicMock()
    triage_service.recompute_from_files = AsyncMock(return_value=escalated)

    result = await validate_plan(
        plan, workspace_path=str(tmp_path), route=route, triage_service=triage_service,
    )

    triage_service.recompute_from_files.assert_awaited_once_with(
        route=route, workspace_path=str(tmp_path), planned_files=["a.py"],
    )
    assert result.escalated_route is escalated


# --- MA8 (PRV-05 run #8, 2026-08-28): obligation_ledger wiring, reproducing
# the exact hardened-planning-phase incident - a refactor plan whose repair
# loop fixed one constraint per attempt but regressed the other. ---

def _run8_plan(refactor_baseline, s4_action):
    s1 = _model_subtask(
        id="s1", depends_on=[],
        planned_files=[PlannedFile(path="src/main/java/com/example/JsonService.java", action=FileAction.MODIFY)],
    )
    s4 = _model_subtask(
        id="s4", depends_on=["s1"],
        planned_files=[PlannedFile(path="src/test/java/com/example/JsonServiceTest.java", action=s4_action)],
    )
    return _plan([s1, s4], kind=ChangeKind.REFACTOR, refactor_baseline=refactor_baseline)


def _run8_workspace(tmp_path):
    service = tmp_path / "src/main/java/com/example/JsonService.java"
    service.parent.mkdir(parents=True)
    service.write_text("class JsonService {}\n")
    # JsonServiceTest.java deliberately does NOT exist on disk.


@pytest.mark.asyncio
async def test_run8_both_constraints_initially_violated(tmp_path):
    _run8_workspace(tmp_path)
    ledger = ObligationLedger()
    result = await validate_plan(
        _run8_plan(None, FileAction.MODIFY), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    assert not result.valid
    assert "REFACTOR_BASELINE_MISSING" in result.reason_codes
    assert "PLANNED_FILE_ACTION_MISMATCH" in result.reason_codes
    assert ledger.current("plan.refactor_baseline.non_blank").status == ObligationStatus.VIOLATED
    assert ledger.current(
        "plan.file.src/test/java/com/example/JsonServiceTest.java.action_consistency"
    ).status == ObligationStatus.VIOLATED


@pytest.mark.asyncio
async def test_run8_repair_fixes_one_constraint_and_records_it_satisfied(tmp_path):
    _run8_workspace(tmp_path)
    ledger = ObligationLedger()
    await validate_plan(
        _run8_plan(None, FileAction.MODIFY), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    result = await validate_plan(
        _run8_plan("", FileAction.CREATE), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=1,
    )
    assert not result.valid
    assert "REFACTOR_BASELINE_MISSING" in result.reason_codes
    assert "PLANNED_FILE_ACTION_MISMATCH" not in result.reason_codes
    assert ledger.current(
        "plan.file.src/test/java/com/example/JsonServiceTest.java.action_consistency"
    ).status == ObligationStatus.SATISFIED


@pytest.mark.asyncio
async def test_run8_regression_detected_and_next_repair_receives_both_conditions(tmp_path):
    """The exact run #8 failure: repair 2 fixes refactor_baseline but
    regresses the already-fixed planned-file action. The ledger must
    detect the regression, and the caller-visible signal (MUST_PRESERVE
    computed from the ledger, oscillation detection) must be available for
    the next repair to receive both conditions."""
    _run8_workspace(tmp_path)
    ledger = ObligationLedger()
    await validate_plan(
        _run8_plan(None, FileAction.MODIFY), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    await validate_plan(
        _run8_plan("", FileAction.CREATE), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=1,
    )
    result = await validate_plan(
        _run8_plan("s4", FileAction.MODIFY), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=2,
    )
    assert not result.valid
    assert "PLANNED_FILE_ACTION_MISMATCH" in result.reason_codes
    assert "REFACTOR_BASELINE_MISSING" not in result.reason_codes

    regressed_ids = [r.obligation_id for r in ledger.regressions]
    assert "plan.file.src/test/java/com/example/JsonServiceTest.java.action_consistency" in regressed_ids

    oscillating = ledger.oscillating_ids(ObligationKind.PLAN_STRUCTURAL_VALIDITY)
    assert "plan.file.src/test/java/com/example/JsonServiceTest.java.action_consistency" in oscillating

    # A next repair honoring BOTH conditions simultaneously must fully pass.
    final = await validate_plan(
        _run8_plan("s4", FileAction.CREATE), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=3,
    )
    assert final.valid, final.errors


# --- Batch 1 (spec §12/§20): owner_subtask_id/terminal_required on the
# recorded obligations, and MUST_PRESERVE relevance filtering fed by the
# real validate_plan() pipeline (not a hand-built ledger). ---

@pytest.mark.asyncio
async def test_plan_structural_obligations_carry_owner_and_terminal_required(tmp_path):
    _run8_workspace(tmp_path)
    ledger = ObligationLedger()
    await validate_plan(
        _run8_plan(None, FileAction.MODIFY), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    action_rec = ledger.current(
        "plan.file.src/test/java/com/example/JsonServiceTest.java.action_consistency"
    )
    assert action_rec.owner_subtask_id == "s4"
    assert action_rec.terminal_required is True

    baseline_rec = ledger.current("plan.refactor_baseline.non_blank")
    assert baseline_rec.owner_subtask_id is None  # plan-level, not owned by a single subtask
    assert baseline_rec.terminal_required is True

    ownership_rec = ledger.current("plan.file.src/main/java/com/example/JsonService.java.ownership")
    assert ownership_rec.owner_subtask_id == "s1"
    assert ownership_rec.terminal_required is True


@pytest.mark.asyncio
async def test_must_preserve_includes_just_fixed_obligation_ahead_of_next_repair(tmp_path):
    """The run-8-shaped scenario, but checking the ACTUAL MUST_PRESERVE
    input WorkflowController would compute (relevant_for_preservation),
    not just the raw ledger state - confirms the just-fixed action-
    consistency obligation would be told to a repair-2 prompt even though
    only refactor_baseline is currently violated (unconditional on `kind`
    since PRV-11, 2026-08-31 - see relevant_for_preservation's own
    docstring)."""
    _run8_workspace(tmp_path)
    ledger = ObligationLedger()
    await validate_plan(
        _run8_plan(None, FileAction.MODIFY), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    await validate_plan(
        _run8_plan("", FileAction.CREATE), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=1,
    )
    violated_ids = [
        r.id for r in ledger.current_by_kind(ObligationKind.PLAN_STRUCTURAL_VALIDITY)
        if r.status == ObligationStatus.VIOLATED
    ]
    assert violated_ids == ["plan.refactor_baseline.non_blank"]
    preserve_ids = [
        r.id for r in ledger.relevant_for_preservation(ObligationKind.PLAN_STRUCTURAL_VALIDITY)
    ]
    assert "plan.file.src/test/java/com/example/JsonServiceTest.java.action_consistency" in preserve_ids


@pytest.mark.asyncio
async def test_unresolved_terminal_obligations_empty_once_plan_fully_valid(tmp_path):
    _run8_workspace(tmp_path)
    ledger = ObligationLedger()
    result = await validate_plan(
        _run8_plan("s4", FileAction.CREATE), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    assert result.valid, result.errors
    assert ledger.unresolved_terminal_obligations() == []


# --- Correctness Continuity Part C (PRV-06, 2026-08-29): plan.
# integration_relationships / ObligationKind.CROSS_SUBTASK_INTEGRATION.
# See IntegrationRelationship's own docstring (plan_schema.py) for the live
# incident - two sibling subtasks each independently satisfied their own
# local goal_spec_compliance while never composing into one behavior. ---

@pytest.mark.asyncio
async def test_integration_relationship_unknown_subtask_id_is_an_error(tmp_path):
    plan = _plan([_model_subtask(id="s2", planned_files=[PlannedFile(path="App.java", action=FileAction.CREATE)])]).model_copy(update={
        "integration_relationships": [IntegrationRelationship(
            id="r1", kind=IntegrationRelationshipKind.USES,
            producer_subtask_ids=["s_ghost"], consumer_subtask_ids=["s2"],
            relationship_statement="App must use a producer that doesn't exist",
        )],
    })

    result = await validate_plan(plan, workspace_path=str(tmp_path))

    assert result.valid is False
    assert result.reason_codes == ["INTEGRATION_RELATIONSHIP_UNKNOWN_SUBTASK"]
    assert any("s_ghost" in e for e in result.errors)


@pytest.mark.asyncio
async def test_valid_integration_relationship_seeds_pending_terminal_obligation(tmp_path):
    s2 = _model_subtask(
        id="s2", depends_on=["s3"],
        planned_files=[PlannedFile(path="App.java", action=FileAction.CREATE)],
    )
    s3 = _model_subtask(id="s3", planned_files=[PlannedFile(path="InMemoryService.java", action=FileAction.CREATE)])
    plan = _plan([s2, s3]).model_copy(update={
        "integration_relationships": [IntegrationRelationship(
            id="r1", kind=IntegrationRelationshipKind.USES,
            producer_subtask_ids=["s3"], consumer_subtask_ids=["s2"],
            relationship_statement="App.java must use InMemoryService.java",
        )],
    })
    ledger = ObligationLedger()

    result = await validate_plan(plan, workspace_path=str(tmp_path), obligation_ledger=ledger, revision=0)

    assert result.valid, result.errors
    rec = ledger.current("plan.integration.r1")
    assert rec is not None
    assert rec.status == ObligationStatus.PENDING
    assert rec.terminal_required is True
    assert rec.kind == ObligationKind.CROSS_SUBTASK_INTEGRATION
    # A PENDING, terminal_required obligation is unresolved by construction -
    # the plan is not yet globally correct just because it's structurally valid.
    assert "plan.integration.r1" in [r.id for r in ledger.unresolved_terminal_obligations()]


@pytest.mark.asyncio
async def test_revalidating_the_same_plan_does_not_clobber_a_settled_integration_status(tmp_path):
    """A plan-repair loop (or any caller) may call validate_plan() again on
    the SAME plan after subtask execution has already resolved an
    integration obligation - the seeding step must never re-record PENDING
    over an already-SATISFIED/VIOLATED status (Part A's own evidence-
    monotonicity spirit applied to seeding, not just re-judgment)."""
    from kriya.workflow.obligations import ObligationAuthority, ObligationRecord

    s2 = _model_subtask(id="s2", planned_files=[PlannedFile(path="App.java", action=FileAction.CREATE)])
    s3 = _model_subtask(id="s3", planned_files=[PlannedFile(path="InMemoryService.java", action=FileAction.CREATE)])
    plan = _plan([s2, s3]).model_copy(update={
        "integration_relationships": [IntegrationRelationship(
            id="r1", kind=IntegrationRelationshipKind.USES,
            producer_subtask_ids=["s3"], consumer_subtask_ids=["s2"],
            relationship_statement="App.java must use InMemoryService.java",
        )],
    })
    ledger = ObligationLedger()
    await validate_plan(plan, workspace_path=str(tmp_path), obligation_ledger=ledger, revision=0)
    ledger.record(ObligationRecord(
        id="plan.integration.r1", kind=ObligationKind.CROSS_SUBTASK_INTEGRATION,
        status=ObligationStatus.VIOLATED, authority=ObligationAuthority.DETERMINISTIC,
        description="d", source="workflow_controller.integration_check", revision=1,
        evidence={"missing_producer_references": ["InMemoryService.java"]}, terminal_required=True,
    ))

    await validate_plan(plan, workspace_path=str(tmp_path), obligation_ledger=ledger, revision=1)

    assert ledger.current("plan.integration.r1").status == ObligationStatus.VIOLATED


# --- canonicalize_planned_file_actions (PRV-05 run #10, 2026-08-28): the
# planner declared action=modify for a test file that did not yet exist and
# reproduced that same wrong value across two full repair rounds despite
# explicit, evidence-grounded correction instructions - confirmed via the
# live run's own persisted planning diagnostics (repository_evidence
# consistent throughout, same single obligation violated identically all
# three revisions). create/modify is fully derivable from os.path.exists(),
# so it should never need a repair round at all. ---

def test_canonicalize_corrects_modify_to_create_for_nonexistent_file(tmp_path):
    _run8_workspace(tmp_path)
    original = _run8_plan("s4", FileAction.MODIFY)
    corrected, corrections = canonicalize_planned_file_actions(original, str(tmp_path))
    assert corrected.subtask_by_id("s4").planned_files[0].action == FileAction.CREATE
    assert len(corrections) == 1
    assert "src/test/java/com/example/JsonServiceTest.java" in corrections[0]
    # The input plan is never mutated - only the returned copy is corrected.
    assert original.subtask_by_id("s4").planned_files[0].action == FileAction.MODIFY


def test_canonicalize_corrects_create_to_modify_for_existing_file(tmp_path):
    _run8_workspace(tmp_path)
    original = _run8_plan("s4", FileAction.CREATE)  # s4's own action is already correct
    original.subtask_by_id("s1").planned_files[0].action = FileAction.CREATE  # forced wrong: JsonService.java DOES exist on disk
    corrected, corrections = canonicalize_planned_file_actions(original, str(tmp_path))
    assert corrected.subtask_by_id("s1").planned_files[0].action == FileAction.MODIFY
    assert len(corrections) == 1


def test_canonicalize_leaves_already_correct_actions_unchanged(tmp_path):
    _run8_workspace(tmp_path)
    plan = _run8_plan("s4", FileAction.CREATE)
    corrected, corrections = canonicalize_planned_file_actions(plan, str(tmp_path))
    assert corrections == []
    assert corrected.subtask_by_id("s1").planned_files[0].action == FileAction.MODIFY
    assert corrected.subtask_by_id("s4").planned_files[0].action == FileAction.CREATE


def test_canonicalize_never_touches_delete_even_when_path_missing(tmp_path):
    _run8_workspace(tmp_path)
    plan = _run8_plan("s4", FileAction.DELETE)
    corrected, corrections = canonicalize_planned_file_actions(plan, str(tmp_path))
    assert corrections == []
    assert corrected.subtask_by_id("s4").planned_files[0].action == FileAction.DELETE


def test_canonicalize_does_not_leak_correction_across_repeated_calls_on_the_same_input(tmp_path):
    """Regression guard for the non-mutating contract itself: calling
    canonicalize_planned_file_actions twice against the SAME input plan
    object, against two different baseline states (e.g. a test double or
    resume path that reuses one plan instance across calls), must not let
    the first call's correction leak into what the second call sees as the
    plan's original declared action."""
    _run8_workspace(tmp_path)
    plan = _run8_plan("s4", FileAction.MODIFY)  # file does not exist yet
    canonicalize_planned_file_actions(plan, str(tmp_path))
    assert plan.subtask_by_id("s4").planned_files[0].action == FileAction.MODIFY

    (tmp_path / "src/test/java/com/example/JsonServiceTest.java").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "src/test/java/com/example/JsonServiceTest.java").write_text("class JsonServiceTest {}\n")
    corrected, corrections = canonicalize_planned_file_actions(plan, str(tmp_path))
    assert corrected.subtask_by_id("s4").planned_files[0].action == FileAction.MODIFY
    assert corrections == []


@pytest.mark.asyncio
async def test_canonicalize_then_validate_plan_closes_run10_incident_without_repair(tmp_path):
    """The exact run #10 shape, end to end: a fresh plan where the planner
    declared action=modify for a file that does not exist yet - after
    canonicalization runs (as the real caller now does before validate_plan),
    the plan must validate clean on the very first attempt, with zero
    PLANNED_FILE_ACTION_MISMATCH and zero VIOLATED action_consistency
    obligation - no repair round required at all."""
    _run8_workspace(tmp_path)
    plan = _run8_plan("s4", FileAction.MODIFY)
    plan, _ = canonicalize_planned_file_actions(plan, str(tmp_path))
    ledger = ObligationLedger()
    result = await validate_plan(
        plan, workspace_path=str(tmp_path), obligation_ledger=ledger, revision=0,
    )
    assert result.valid, result.errors
    assert "PLANNED_FILE_ACTION_MISMATCH" not in result.reason_codes
    assert ledger.current(
        "plan.file.src/test/java/com/example/JsonServiceTest.java.action_consistency"
    ).status == ObligationStatus.SATISFIED


# --- SUBTASK_SEMANTIC_CONTRACT obligation recording (PRV-17, 2026-09-07,
# Production Validation P7) - the deterministic source layer behind the
# repair-loop's requires/provides regression guard (workflow_controller.py's
# _semantic_contract_must_preserve_lines / _semantic_contract_regression_
# subtasks). validate_plan()'s own requires/provides correctness checks
# (SUBTASK_REQUIREMENT_UNPROVIDED, SEMANTIC_DEPENDENCY_EDGE_MISSING,
# AMBIGUOUS_SUBTASK_CAPABILITY_PROVIDER) already computed this fact every
# round and simply never recorded it - these tests exercise the REAL
# validate_plan() pipeline, not a hand-built ledger, the same discipline
# test_run8_* above already established. ---

def _requires_provides_plan(s3_requires):
    s2 = _model_subtask(
        id="s2", provides=["cap_a"],
        planned_files=[PlannedFile(path="src/main/Producer.java", action=FileAction.CREATE)],
    )
    s3 = _model_subtask(
        id="s3", depends_on=["s2"], requires=s3_requires,
        planned_files=[PlannedFile(path="src/main/Consumer.java", action=FileAction.CREATE)],
    )
    return _plan([s2, s3])


@pytest.mark.asyncio
async def test_correctly_wired_requires_records_satisfied(tmp_path):
    ledger = ObligationLedger()
    result = await validate_plan(
        _requires_provides_plan(["cap_a"]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    assert result.valid, result.errors
    rec = ledger.current("plan.subtask.s3.requires.cap_a")
    assert rec.status == ObligationStatus.SATISFIED
    assert rec.evidence["relation"] == "requires"
    assert rec.evidence["subtask_id"] == "s3"
    assert rec.owner_subtask_id == "s3"


@pytest.mark.asyncio
async def test_unprovided_requirement_records_violated(tmp_path):
    ledger = ObligationLedger()
    result = await validate_plan(
        _requires_provides_plan(["cap_ghost"]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    assert not result.valid
    assert "SUBTASK_REQUIREMENT_UNPROVIDED" in result.reason_codes
    assert ledger.current(
        "plan.subtask.s3.requires.cap_ghost"
    ).status == ObligationStatus.VIOLATED


@pytest.mark.asyncio
async def test_missing_depends_on_edge_records_violated(tmp_path):
    s2 = _model_subtask(
        id="s2", provides=["cap_a"],
        planned_files=[PlannedFile(path="src/main/Producer.java", action=FileAction.CREATE)],
    )
    s3 = _model_subtask(
        id="s3", requires=["cap_a"],  # no depends_on=["s2"]
        planned_files=[PlannedFile(path="src/main/Consumer.java", action=FileAction.CREATE)],
    )
    ledger = ObligationLedger()
    result = await validate_plan(
        _plan([s2, s3]), workspace_path=str(tmp_path), obligation_ledger=ledger, revision=0,
    )
    assert not result.valid
    assert "SEMANTIC_DEPENDENCY_EDGE_MISSING" in result.reason_codes
    assert ledger.current(
        "plan.subtask.s3.requires.cap_a"
    ).status == ObligationStatus.VIOLATED


@pytest.mark.asyncio
async def test_unambiguous_provides_records_satisfied(tmp_path):
    ledger = ObligationLedger()
    result = await validate_plan(
        _requires_provides_plan(["cap_a"]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    assert result.valid, result.errors
    rec = ledger.current("plan.capability.cap_a.provider")
    assert rec.status == ObligationStatus.SATISFIED
    assert rec.evidence["relation"] == "provides"
    assert rec.evidence["subtask_id"] == "s2"
    assert rec.owner_subtask_id == "s2"


@pytest.mark.asyncio
async def test_ambiguous_provides_records_violated_with_no_single_owner(tmp_path):
    s2a = _model_subtask(
        id="s2a", provides=["cap_a"],
        planned_files=[PlannedFile(path="src/main/ProducerA.java", action=FileAction.CREATE)],
    )
    s2b = _model_subtask(
        id="s2b", provides=["cap_a"],
        planned_files=[PlannedFile(path="src/main/ProducerB.java", action=FileAction.CREATE)],
    )
    ledger = ObligationLedger()
    result = await validate_plan(
        _plan([s2a, s2b]), workspace_path=str(tmp_path), obligation_ledger=ledger, revision=0,
    )
    assert not result.valid
    assert "AMBIGUOUS_SUBTASK_CAPABILITY_PROVIDER" in result.reason_codes
    rec = ledger.current("plan.capability.cap_a.provider")
    assert rec.status == ObligationStatus.VIOLATED
    assert rec.owner_subtask_id is None


@pytest.mark.asyncio
async def test_requirement_silently_dropped_between_revisions_is_recorded_violated(tmp_path):
    """The exact P7 defect: revision 0 correctly validates s3.requires=
    ['cap_a']; revision 1's plan silently drops it to [] while fixing
    something unrelated. The per-entry requires loop never iterates an
    empty list, so nothing would flag this without the closing post-pass -
    this proves that post-pass fires and produces a real regression
    event, the same primitive ObligationLedger.record() already uses for
    every other same-authority SATISFIED->VIOLATED transition."""
    ledger = ObligationLedger()
    await validate_plan(
        _requires_provides_plan(["cap_a"]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    assert ledger.current("plan.subtask.s3.requires.cap_a").status == ObligationStatus.SATISFIED
    before = len(ledger.regressions)

    await validate_plan(
        _requires_provides_plan([]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=1,
    )

    rec = ledger.current("plan.subtask.s3.requires.cap_a")
    assert rec.status == ObligationStatus.VIOLATED
    assert rec.evidence.get("dropped_between_revisions") is True
    assert rec.evidence.get("subtask_id") == "s3"
    new_regressions = ledger.regressions[before:]
    assert any(r.obligation_id == "plan.subtask.s3.requires.cap_a" for r in new_regressions)


@pytest.mark.asyncio
async def test_requirement_still_present_is_not_spuriously_flagged_as_dropped(tmp_path):
    """Sanity counterpart to the drop test above: re-validating the SAME
    unchanged plan across two revisions must never spuriously regress the
    still-present requirement (the post-pass's own `pair in
    current_requires_pairs` skip)."""
    ledger = ObligationLedger()
    await validate_plan(
        _requires_provides_plan(["cap_a"]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    before = len(ledger.regressions)
    result = await validate_plan(
        _requires_provides_plan(["cap_a"]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=1,
    )
    assert result.valid, result.errors
    assert ledger.current("plan.subtask.s3.requires.cap_a").status == ObligationStatus.SATISFIED
    assert ledger.regressions[before:] == []


@pytest.mark.asyncio
async def test_capability_silently_dropped_from_every_provides_is_recorded_violated(tmp_path):
    """Provides-side counterpart to the requires drop test: revision 0
    correctly validates cap_a provided by s2; revision 1's plan drops
    cap_a from EVERY subtask's provides entirely (not just made
    ambiguous) - must be recorded VIOLATED, preserving the last known
    owner (s2) in evidence/owner_subtask_id, not nulled out the way a
    genuinely ambiguous capability correctly is."""
    ledger = ObligationLedger()
    await validate_plan(
        _requires_provides_plan(["cap_a"]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=0,
    )
    before = len(ledger.regressions)

    s2_no_longer_provides = _model_subtask(
        id="s2", planned_files=[PlannedFile(path="src/main/Producer.java", action=FileAction.CREATE)],
    )
    s3_no_requires = _model_subtask(
        id="s3", depends_on=["s2"],
        planned_files=[PlannedFile(path="src/main/Consumer.java", action=FileAction.CREATE)],
    )
    await validate_plan(
        _plan([s2_no_longer_provides, s3_no_requires]), workspace_path=str(tmp_path),
        obligation_ledger=ledger, revision=1,
    )

    rec = ledger.current("plan.capability.cap_a.provider")
    assert rec.status == ObligationStatus.VIOLATED
    assert rec.evidence.get("dropped_between_revisions") is True
    assert rec.owner_subtask_id == "s2"
    new_regressions = ledger.regressions[before:]
    assert any(r.obligation_id == "plan.capability.cap_a.provider" for r in new_regressions)


@pytest.mark.asyncio
async def test_ambiguous_capability_error_text_names_every_provider_subtask(tmp_path):
    """AMBIGUOUS_SUBTASK_CAPABILITY_PROVIDER's error text must explicitly
    name every contending subtask via the `subtask(s) [...]` convention -
    the repair loop's own _subtask_ids_mentioned() exemption (workflow_
    controller.py) depends on this to recognize a targeted provides fix as
    legitimately implicated, not an unrelated silent regression."""
    s2a = _model_subtask(
        id="s2a", provides=["cap_a"],
        planned_files=[PlannedFile(path="src/main/ProducerA.java", action=FileAction.CREATE)],
    )
    s2b = _model_subtask(
        id="s2b", provides=["cap_a"],
        planned_files=[PlannedFile(path="src/main/ProducerB.java", action=FileAction.CREATE)],
    )
    result = await validate_plan(_plan([s2a, s2b]), workspace_path=str(tmp_path))
    error_text = " ".join(result.errors)
    assert "subtask(s) ['s2a', 's2b']" in error_text or "subtask(s) ['s2b', 's2a']" in error_text

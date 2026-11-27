"""Code Intelligence R1 slice 2, item 6: the Developer receives exact T0.

End to end through the real direct run (the model is scripted at the
transport seam, so every prompt is the one Kriya builds): fused localization
finds the member the goal names, the known-target seam renders its exact
CURRENT body bound to its lines and raw revision, and the Code Intelligence
package beside it (enclosing declarations, sibling signatures, linked
configuration). The index is deliberately stale - it holds an older body -
and must never be what the Developer is shown as the target.
"""
import asyncio
import json
import os
import subprocess
import textwrap
from unittest.mock import AsyncMock, patch

from _fake_embedding import StaticEmbedder
from _protocol_responses import as_requested

from kriya.analyzer.analyzer import RepositoryAnalyzer
from kriya.config import AppConfig
from kriya.core import model_runtime
from kriya.core.kernel import Kernel
from kriya.core.llm import LLMClient
from kriya.workflow.context_budget import build_known_target_context
from kriya.workflow.state import GenerationState
from kriya.workflow.workflow import WorkflowEngine

TARGET = "src/main/java/shop/OrderService.java"
INDEXED_BODY = "        return subtotal - discount;"
CURRENT_BODY = "        return subtotal - discount - loyaltyCredit(subtotal);"


def _source(body: str) -> str:
    return textwrap.dedent("""\
        package shop;

        import java.math.BigDecimal;
        import java.util.List;

        public class OrderService {
            @Value("${orders.discount}")
            private int discount;

            public OrderService() {
            }

            public int total(int subtotal) {
        BODY
            }

            int loyaltyCredit(int subtotal) {
                return subtotal / 100;
            }
        }
        """).replace("BODY", body)


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=repo, check=True,
                   capture_output=True)


def _config(tmp_path):
    cfg = AppConfig()
    cfg.llm.model = "dev-model"
    cfg.llm.context_window = 32768
    cfg.llm.extra_body = {}
    cfg.llm_chain = []
    cfg.autonomy.mode = "guardrails"
    cfg.autonomy.run_verification_enabled = False
    cfg.autonomy.spec_compliance_enabled = False
    cfg.paths.skills = str(tmp_path / "skills")
    cfg.paths.memory = str(tmp_path / "memory")
    cfg.logging.file_enabled = False
    cfg.logging.run_file_enabled = False
    return cfg


def _workspace(tmp_path, cfg, source=None):
    workspace = tmp_path / "ws"
    (workspace / "src/main/java/shop").mkdir(parents=True)
    (workspace / "src/main/resources").mkdir(parents=True)
    (workspace / TARGET).write_text(source or _source(INDEXED_BODY))
    (workspace / "src/main/resources/application.properties").write_text("orders.discount=5\n")
    _git(workspace, "init", "-q")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-qm", "base")
    embedder = StaticEmbedder([0.3, 0.4, 0.5])
    asyncio.run(RepositoryAnalyzer(str(workspace)).index_repository(
        cfg, generate_conventions_skill=False, embedding_client=embedder))
    # The member changes after indexing: the index now holds an older body.
    (workspace / TARGET).write_text(source or _source(CURRENT_BODY))
    _git(workspace, "commit", "-qam", "change total", "--allow-empty")
    return workspace, embedder


def _run(tmp_path, goal, source=None, configure=None):
    model_runtime.clear_model_runtime_cache()
    cfg = _config(tmp_path)
    if configure is not None:
        configure(cfg)
    workspace, embedder = _workspace(tmp_path, cfg, source)
    developer = []

    async def transport(llm, client, model, system_prompt, user_prompt, *args, **kwargs):
        del llm, client, model, args, kwargs
        first = (system_prompt or "").splitlines()[0] if system_prompt else ""
        if "File List Planner" in first:
            content = json.dumps({"files": [TARGET]})
        elif "Developer Agent" in first:
            developer.append(user_prompt)
            content = as_requested("FIX ANALYSIS: none.\nSEARCH:\n" + CURRENT_BODY + "\nREPLACE:\n"
                                   + CURRENT_BODY + "\n", system_prompt, TARGET)
        else:
            content = "Review: Approved"
        tokens = len(((system_prompt or "") + (user_prompt or "")).encode()) * 2 // 7
        return {"content": content, "reasoning_chars": 0, "prompt_tokens": tokens, "completion_tokens": 5,
                "finish_reason": "stop", "provider_metadata": {}}

    events = []
    real_record = GenerationState.record_event

    def record(state, event):
        events.append(event)
        return real_record(state, event)

    engine = WorkflowEngine(Kernel(config=cfg), LLMClient(cfg))
    with patch.object(LLMClient, "_request_once", new=transport), \
         patch.object(GenerationState, "record_event", new=record), \
         patch("kriya.memory.embedding.configured_client", return_value=embedder), \
         patch("kriya.tools.validate.PolymorphicValidator.run_compile_check",
               new=lambda *a, **k: {"success": True, "output": "ok"}), \
         patch("kriya.tools.validate.PolymorphicValidator.run_tests",
               new=lambda *a, **k: {"success": True, "output": "ok"}):
        asyncio.run(engine.run_generation_workflow(
            goal=goal, workspace_path=str(workspace), predetermined_plan=f"Repair {TARGET}",
            predetermined_design="", predetermined_architect_files=[TARGET],
            approval_callback=AsyncMock(return_value=True)))
    return developer, events


def test_first_attempt_shows_the_exact_current_target_whole_once_never_the_indexed_body(tmp_path):
    """DEVELOPER-CONTEXT-AUTHORITY-001: attempt 1's target fits, so it is shown whole - its CURRENT bytes, exactly once, in one
    owner block - and no retry grounding runs before any failure (6f617d8 rendered a retry member view first, then the attempt-1
    package again: two owner blocks; B1 run 6 s1 attempt 1 carried ConfigUtils.java twice)."""
    developer, events = _run(tmp_path, "OrderService.total must also subtract the loyalty credit exactly once")
    assert developer, "no Developer request was made"
    prompt = developer[0]
    assert prompt.count("=== EXISTING OWNER") == 1 and prompt.count("OWNER CONTRACT: EXISTING SOURCE") == 1
    assert "=== EXISTING OWNER (full source, tier=full): " + TARGET + " ===" in prompt
    assert prompt.count(_source(CURRENT_BODY)) == 1 and prompt.count(CURRENT_BODY) == 1
    assert "tier=member_exact" not in prompt
    assert INDEXED_BODY not in prompt
    assert not [e for e in events if e.kind == "context.retry_member_hint_package" and e.attempt == 1]
    [package] = [e.details for e in events if e.kind == "context.known_target_package" and e.attempt == 1]
    assert {(tier["path"], tier["tier"]) for tier in package["tiers"] if tier["member_id"] is None} == {(TARGET, "full")}
    # The goal names the member exactly: deterministic localization is
    # clear, so no model is consulted (CI-6 is ambiguity-only).
    [decision] = [e.details for e in events if e.kind == "localization.decision"]
    assert (decision["reason_code"], decision["called"]) == ("LOCALIZATION_CLEAR", False)
    retrieval = [e for e in events if e.kind == "retrieval.code_intelligence"]
    assert retrieval and retrieval[0].details["source"] == "code_intelligence"
    assert retrieval[0].details["candidates"][0]["lookup_key"] == "shop.OrderService.total"


def test_a_genuine_retry_receives_exact_current_t0_with_its_package_never_the_indexed_body(tmp_path):
    """After a real failure the retry keeps the grounded member (a173191: a failure with no locator still grounds the planned
    targets), bound to its lines and raw revision, with the Code Intelligence package beside it - all from the current bytes."""
    developer, events = _run(tmp_path, "OrderService.total must also subtract the loyalty credit exactly once")
    assert len(developer) >= 2, "the scripted no-op edit must fail attempt 1 and reach a retry"
    prompt = developer[1]
    owner = prompt[prompt.index("=== EXISTING OWNER (member OrderService.total"):]
    header, body = owner.split("===\n", 1)[0], owner.split("===\n", 1)[1]
    # T0: the CURRENT bytes, bound to their exact lines and raw revision.
    assert "lines 13-15" in header and "revision " in header and "tier=member_exact" in header
    assert CURRENT_BODY in body.split("=== EXISTING OWNER")[0]
    assert INDEXED_BODY not in prompt
    # The package beside it, from the same current bytes.
    contract = prompt[prompt.index("OWNER CONTRACT: EXISTING SOURCE"):]
    assert "#### Enclosing declarations (read-only)" in contract
    assert "package shop;" in contract and "public class OrderService" in contract
    assert '@Value("${orders.discount}") private int discount' in contract
    assert "import java.util.List;" not in contract  # imports the member does not use stay out of the package
    assert "int loyaltyCredit(int subtotal)" in contract  # sibling signatures
    assert "src/main/resources/application.properties:1  orders.discount=5" in contract  # T3
    [retry] = [e.details for e in events if e.kind == "context.retry_member_hint_package" and e.attempt == 2]
    assert TARGET in retry["target_files"]
    composition = [e.details for e in events if e.kind == "developer.prompt_composition"][1]
    assert composition["t0_member_tokens"] > 0 and composition["t0_header_tokens"] > 0
    assert composition["t3_tokens"] > 0 and composition["sibling_signatures_tokens"] > 0
    assert composition["prompt_tokens_reported"] > composition["t0_member_tokens"]


def test_skills_and_optional_context_cannot_evict_t0(tmp_path):
    """T0 is admitted against its own room: with the shared budget already
    exhausted (skills, references, graph context took it), the exact member
    is still rendered; without that room the old path dropped it."""
    workspace = tmp_path / "ws"
    (workspace / "src/main/java/shop").mkdir(parents=True)
    (workspace / TARGET).write_text(_source(CURRENT_BODY))
    hints = {TARGET: ["OrderService.total"]}
    rendered, package = build_known_target_context([TARGET], str(workspace), None, 0, member_hints=hints,
                                                   exact_member_budget=2000)
    exact = [item for item in package.relevant_files if item.tier == "member_exact"]
    assert [item.member_id for item in exact] == ["OrderService.total"]
    assert CURRENT_BODY in rendered
    _, starved = build_known_target_context([TARGET], str(workspace), None, 0, member_hints=hints)
    assert not [item for item in starved.relevant_files if item.tier == "member_exact"]


def test_the_package_is_built_from_the_resolved_current_bytes_not_the_index(tmp_path):
    """A worktree holding newer bytes than the workspace and the index:
    both the exact member and its package come from the worktree."""
    workspace, worktree = tmp_path / "ws", tmp_path / "wt"
    for root, body in ((workspace, INDEXED_BODY), (worktree, CURRENT_BODY)):
        (root / "src/main/java/shop").mkdir(parents=True)
        (root / TARGET).write_text(_source(body).replace("loyaltyCredit", "credit" if root is worktree else
                                                         "loyaltyCredit"))
    rendered, package = build_known_target_context(
        [TARGET], str(workspace), str(worktree), 4000, member_hints={TARGET: ["OrderService.total"]})
    assert "int credit(int subtotal)" in rendered and "loyaltyCredit" not in rendered.split("Enclosing")[1]
    kinds = {item.reason for item in package.relevant_files}
    assert {"known_target_member_exact", "known_target_member_package"} <= kinds
    assert not any(item.is_exact for item in package.relevant_files if item.reason == "known_target_member_package")


def test_a_failing_package_build_keeps_the_exact_member_and_plain_signatures(tmp_path, monkeypatch):
    from kriya.code_intel import service as service_module

    workspace = tmp_path / "ws"
    (workspace / "src/main/java/shop").mkdir(parents=True)
    (workspace / TARGET).write_text(_source(CURRENT_BODY))
    monkeypatch.setattr(service_module.CodeIntelligenceService, "build_context",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    rendered, package = build_known_target_context(
        [TARGET], str(workspace), None, 4000, member_hints={TARGET: ["OrderService.total"]})
    reasons = [item.reason for item in package.relevant_files]
    assert reasons == ["known_target_member_exact", "known_target_sibling_signatures"]
    assert CURRENT_BODY in rendered
    assert os.path.exists(workspace / TARGET)


def test_prompt_composition_counts_rendered_sections_and_provider_prefill():
    from kriya.workflow.prompt_composition import prompt_composition

    context = ("=== EXISTING OWNER (member A.m, lines 1-3, revision abc, tier=member_exact): A.java ===\n"
               + "x" * 400 + "\n\n=== EXISTING OWNER (full source, tier=signatures): A.java ===\n"
               "### Context for a.A.m (A.java)\n\n#### Enclosing declarations (read-only)\n" + "h" * 80
               + "\n\n#### Linked tests (read-only)\n" + "t" * 40 + "\n\n#### Linked configuration (read-only)\n"
               + "c" * 20)
    details = prompt_composition(context, "s" * 100, prompt_tokens_reported=900,
                                 provider_metadata={"prompt_eval_ms": 1500, "load_ms": 20},
                                 prefix_reuse={"prefix_shared_chars": 4000, "prefix_break": "user"})
    assert (details["t0_member_tokens"], details["t0_header_tokens"], details["t2_tokens"],
            details["t3_tokens"], details["t1_tokens"]) == (100, 20, 10, 5, 0)
    assert (details["skills_tokens"], details["prompt_tokens_reported"], details["prefill_seconds"],
            details["load_seconds"]) == (25, 900, 1.5, 0.02)
    assert (details["prefix_shared_tokens"], details["prefix_break"]) == (1000, "user")


def test_common_prefix_length():
    from kriya.core.llm import _common_prefix_length

    assert _common_prefix_length("", "abc") == 0
    assert _common_prefix_length("abcdef", "abcxyz") == 3
    assert _common_prefix_length("abc", "abcdef") == 3
    assert _common_prefix_length("x" * 5000 + "a", "x" * 5000 + "b") == 5000


def test_each_request_reports_the_prefix_it_shares_with_the_previous_one_to_its_model():
    """Measured through the real native transport: the first request shares
    nothing; an identical one shares everything; a different system prompt
    breaks the prefix in the system message, a different user tail in the
    user message - counts only, never text."""
    import asyncio

    from test_provider_contract_native import _config as native_config
    from test_provider_contract_native import _NativeServer

    from kriya.core.llm import LLMClient

    server = _NativeServer()
    try:
        llm = LLMClient(native_config(server.url))

        async def run():
            out = []
            for system, user in (("sys", "shared context + tail A"), ("sys", "shared context + tail A"),
                                 ("sys", "shared context + tail B"), ("SYS", "shared context + tail B")):
                result = await llm.complete_result(system, user)
                assert "prefix_shared_chars" not in result.provider_metadata  # Kriya's count, not the provider's
                out.append((result.prefix_reuse["prefix_shared_chars"], result.prefix_reuse["prefix_break"]))
            await llm.aclose()
            return out

        assert asyncio.run(run()) == [(0, "first_request"), (26, "none"), (25, "user"), (0, "system")]
    finally:
        server.close()


def test_the_analysis_stage_adds_the_members_calling_a_dependency_callee_the_goal_names(tmp_path):
    """LOCALIZATION-EXTERNAL-CALLEE-FLOOR-001 through the real direct run (real analyzer index, real analysis stage): the goal names the
    JDK's Objects.requireNonNull, which this repository does not declare; the floor finds the member holding its written call and the
    stage records it beside the localization's member hints (the Developer's known-target package reads those hints)."""
    source = _source(CURRENT_BODY).replace("import java.util.List;", "import java.util.List;\nimport java.util.Objects;").replace(
        "        return subtotal / 100;", "        Objects.requireNonNull(this, \"self\");\n        return subtotal / 100;")
    _developer, events = _run(tmp_path, 'In OrderService, replace each call of the form Objects.requireNonNull(x, "message") with '
                                        'Validate.notNull(x, "message").', source=source)
    [floor] = [e.details for e in events if e.kind == "localization.external_callee_floor"]
    assert floor["members"] == {TARGET: ["OrderService.loyaltyCredit"]}, floor


def test_a_target_too_large_to_show_whole_still_investigates_when_its_hinted_members_are_shown_exactly(tmp_path):
    """Through the real composition (real index, analysis stage, attempt-1 known-target package): the target is far larger than the request
    can show whole, the goal names OrderService.total, the package shows that member exactly. Formerly (SO-INVESTIGATION-SKIP-001) the
    pre-pass was skipped; DEVELOPER-INVESTIGATION-REACH-001: shown members say nothing about their dependencies, so the pre-pass runs (one
    model turn here, the scripted model proposing at once) and the finding is recorded as advisory evidence."""
    from kriya.config.config import ModelCapabilities

    filler = "".join(f"    int filler{i}(int v) {{\n        return v + {i};\n    }}\n\n" for i in range(1500))
    source = _source(CURRENT_BODY).replace("    int loyaltyCredit(int subtotal) {", filler + "    int loyaltyCredit(int subtotal) {")

    def investigating(cfg):
        cfg.autonomy.developer_investigation_enabled = True
        cfg.llm.capabilities = ModelCapabilities(native_tool_calls=True)

    _developer, events = _run(tmp_path, "OrderService.total must also subtract the loyalty credit exactly once", source=source,
                              configure=investigating)
    first = [e for e in events if e.kind.startswith("investigation.") and e.attempt == 1]   # later retries of the scripted no-op edit may investigate
    assert [e.kind for e in first] == ["investigation.targets_already_shown", "investigation.completed"], [e.kind for e in first]
    assert "OrderService.total" in first[0].details["members_shown_exact"][TARGET] and first[0].details["targets_shown_whole"] == []
    assert first[1].details["turns_used"] == 1 and first[1].details["terminal_reason"] == "PROPOSE"


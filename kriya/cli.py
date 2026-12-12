import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Collection, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import click

from kriya.agents import ReviewerAgent
from kriya.analyzer import RepositoryAnalyzer
from kriya.build_info import version_line, version_report
from kriya.cli_commands.authority import _authority_fail as _authority_fail
from kriya.cli_commands.authority import _authority_local_path as _authority_local_path
from kriya.cli_commands.authority import _authority_state as _authority_state
from kriya.cli_commands.authority import _authority_user_errors as _authority_user_errors
from kriya.cli_commands.authority import _print_pending as _print_pending
from kriya.cli_commands.authority import authority_approve as authority_approve
from kriya.cli_commands.authority import authority_group as authority_group
from kriya.cli_commands.authority import authority_inspect as authority_inspect
from kriya.cli_commands.authority import authority_revoke as authority_revoke
from kriya.cli_commands.common import _user_error_text as _user_error_text
from kriya.cli_commands.metrics import metrics_adjudicate as metrics_adjudicate
from kriya.cli_commands.metrics import metrics_adjudications as metrics_adjudications
from kriya.cli_commands.metrics import metrics_group as metrics_group
from kriya.cli_commands.metrics import metrics_report as metrics_report
from kriya.cli_commands.runs import _RUNS_EXIT_ACTION_REQUIRED as _RUNS_EXIT_ACTION_REQUIRED
from kriya.cli_commands.runs import _RUNS_EXIT_PERSISTENCE_FAILED as _RUNS_EXIT_PERSISTENCE_FAILED
from kriya.cli_commands.runs import _RUNS_EXIT_RUN_ACTIVE as _RUNS_EXIT_RUN_ACTIVE
from kriya.cli_commands.runs import _echo_audit_degraded as _echo_audit_degraded
from kriya.cli_commands.runs import _print_direct_entry as _print_direct_entry
from kriya.cli_commands.runs import _print_recovery_assessment as _print_recovery_assessment
from kriya.cli_commands.runs import _print_tool_entry as _print_tool_entry
from kriya.cli_commands.runs import _runs_durable_write_failed as _runs_durable_write_failed
from kriya.cli_commands.runs import _runs_short as _runs_short
from kriya.cli_commands.runs import _runs_state as _runs_state
from kriya.cli_commands.runs import _runs_tool_abandon_direct as _runs_tool_abandon_direct
from kriya.cli_commands.runs import _runs_tool_dispose as _runs_tool_dispose
from kriya.cli_commands.runs import _runs_tool_disposition_options as _runs_tool_disposition_options
from kriya.cli_commands.runs import _runs_workspace_option as _runs_workspace_option
from kriya.cli_commands.runs import runs_group as runs_group
from kriya.cli_commands.runs import runs_prune as runs_prune
from kriya.cli_commands.runs import runs_recover as runs_recover
from kriya.cli_commands.runs import runs_status as runs_status
from kriya.cli_commands.runs import runs_tool_abandon as runs_tool_abandon
from kriya.cli_commands.runs import runs_tool_inspect as runs_tool_inspect
from kriya.cli_commands.runs import runs_tool_retry as runs_tool_retry
from kriya.cli_commands.static_analysis import _static_analysis_workspace as _static_analysis_workspace
from kriya.cli_commands.static_analysis import static_analysis_group as static_analysis_group
from kriya.cli_commands.static_analysis import static_analysis_revoke as static_analysis_revoke
from kriya.cli_commands.static_analysis import static_analysis_scan as static_analysis_scan
from kriya.cli_commands.static_analysis import static_analysis_status as static_analysis_status
from kriya.cli_commands.static_analysis import static_analysis_waive as static_analysis_waive
from kriya.cli_commands.static_analysis import static_analysis_waivers as static_analysis_waivers
from kriya.cli_output import GenerateOutput, applied_requirements_open_lines, no_progress_stop_message, result_exit_code
from kriya.config import AppConfig, load_config
from kriya.config.environment import child_environment
from kriya.control.commit_state import UncertainWorkspaceStateError
from kriya.control.run_coordinator import DurableWriteError, begin_mutating_run, transition_mutating_run
from kriya.control.run_ownership import WorkspaceLockHeldError
from kriya.control.run_record import NO_REQUIREMENT_SET_TRUTH_OF_TOOL_EXECUTION, RunLifecycle
from kriya.core import LLMClient
from kriya.core.kernel import Kernel
from kriya.core.logging_setup import LogDirectoryError, configure_logging
from kriya.core.state_paths import trace_db_path
from kriya.foundation.redaction import redact_text, redact_value
from kriya.platform import git_argv, git_environment
from kriya.platform.services import ENTRY_REFUSED_EXIT_CODE
from kriya.platform.services import entry_refusal as platform_entry_refusal
from kriya.plugins.plugin import PluginManager
from kriya.policy.approval import (
    APPROVAL_DECISION_NOT_RECORDED,
    APPROVAL_LAUNCH_CANNOT_ASK,
    ApprovalOutcome,
    TypedApprovalCallback,
    classify_approval_answer,
)
from kriya.prompt import PromptEngine
from kriya.skills import SkillEngine
from kriya.workflow import WorkflowEngine
from kriya.workflow.failure_reporting import dominant_category
from kriya.workflow.workflow_controller import WorkflowController

# E14: the command groups moved to kriya/cli_commands/ are registered on main below; every moved name stays
# importable from kriya.cli as the same object (re-exported here). Removed in P1 (the importers switch).
logger = logging.getLogger(__name__)

def _get_global_skills_dir() -> str:
    """Kriya's own shared, global skill library directory - not any project-local
    skills override. Extracted as its own function so tests can patch it rather than
    risk writing test data into the real shared skills on disk."""
    kriya_install_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    return os.path.join(kriya_install_dir, "skills")

async def _initialize_plugins_tolerant(kernel: Kernel, pm: PluginManager) -> Dict[str, Optional[Exception]]:
    """Attempts each discovered plugin's initialize() independently, so one
    broken plugin can't prevent the others - or their tools - from becoming
    available. Deliberately not PluginManager.initialize_all(), which raises
    on the first failure and aborts before later plugins are even attempted -
    every real call site in this file uses this tolerant wrapper instead
    (initialize_all() is fail-fast by design for a hypothetical caller that
    wants it, not something anything in production actually calls today;
    confirmed via a repo-wide search, corrected here 2026-08-12 after this
    docstring previously claimed real "kernel-startup call sites" for it that
    don't exist). Returns {plugin_name: None-or-exception} so a caller can
    report per-plugin status or just log failures and move on."""
    results: Dict[str, Optional[Exception]] = {}
    for p in pm.list_plugins():
        try:
            await p.initialize()
            await kernel.events.emit("plugin_initialized", {"plugin_name": p.name, "plugin": p})
            results[p.name] = None
        except Exception as e:
            logger.error(f"Plugin '{p.name}' failed to initialize, its tools will be unavailable: {e}")
            results[p.name] = e
    return results



def _bootstrap_logging(cfg: AppConfig, file_logging: bool = True) -> None:
    """configure_logging() with a typed log-directory failure turned into a
    clean CLI error instead of a traceback."""
    try:
        configure_logging(cfg, file_logging=file_logging)
    except LogDirectoryError as error:
        click.secho(f"Error configuring logging: {error}", fg="red", err=True)
        sys.exit(1)


async def _closing(llm: Any, coroutine: Any) -> Any:
    """Run ``coroutine``, then close ``llm``'s transports deterministically
    (PROVIDER-CONTRACT-001): on every exit path, SystemExit included."""
    try:
        return await coroutine
    finally:
        await llm.aclose()

def _print_version(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    """KRIYA-VERSION-001: eager, so it answers before any configuration is
    loaded (it needs none, and must work in any directory)."""
    if value and not ctx.resilient_parsing:
        click.echo(version_line())
        ctx.exit()


class _EntryGuardedGroup(click.Group):
    """S5 (OI-101): the platform decision (kriya.platform, the OS-mechanism owner) runs before click parses anything -
    ``--config`` is a ``click.Path(exists=True)`` that stats its file while parsing and ``--version`` is eager - so on an
    unsupported platform nothing reads the workspace or applies policy. The group's registration is unchanged."""

    def main(self, *args: Any, **kwargs: Any) -> Any:
        refusal = platform_entry_refusal()
        if refusal is not None:
            click.echo(str(refusal), err=True)
            sys.exit(ENTRY_REFUSED_EXIT_CODE)
        return super().main(*args, **kwargs)


@click.group(cls=_EntryGuardedGroup, invoke_without_command=True)
@click.option('--version', is_flag=True, expose_value=False, is_eager=True, callback=_print_version,
              help='Print the Kriya version and the exact source it was built from, then exit.')
@click.option('--config', '-c', type=click.Path(exists=True), help='Path to Kriya configuration YAML file.')
@click.option('--trust-file', type=click.Path(), default=None,
              help="SEC-009 P2: path to an operator/CI-supplied approval artifact "
              "(see `kriya authority approve --out`), for non-interactive authorization "
              "of security-authority configuration. Must resolve outside the workspace - "
              "an in-repository path is refused, never silently ignored. Defaults to the "
              "KRIYA_TRUST_FILE environment variable when not passed.")
@click.pass_context
def main(ctx: click.Context, config: Optional[str], trust_file: Optional[str]) -> None:
    """Kriya - Production-Grade AI Engineering Platform CLI."""
    ctx.ensure_object(dict)
    ctx.obj['config_path'] = config
    ctx.obj['trust_file'] = trust_file
    # SEC-009 P2: `kriya authority inspect/approve/revoke` must stay reachable
    # even when the CURRENT configuration has pending/denied security-authority
    # fields - otherwise a user could never run the one command that lets them
    # see and resolve exactly the problem being reported. Every other
    # subcommand still goes through the normal, potentially-denying
    # load_config() below, unchanged.
    # PRD-008: `kriya runs` (status/recover/prune) likewise - a workspace
    # blocked on an interrupted commit must be recoverable without loading
    # repository-controlled configuration.
    # KRIYA-VERSION-001: `kriya version` reads only the installed package; it
    # must answer in any directory, whatever configuration is there.
    if ctx.invoked_subcommand in ('authority', 'runs', 'version', 'kup-stdio'):
        return
    try:
        ctx.obj['config'] = load_config(config, trust_file=trust_file)
    except Exception as e:
        if ctx.invoked_subcommand in ('doctor', 'traces', 'evidence'):
            # PRD-010: `doctor --production --json` must still emit a parseable
            # (failing) report; the doctor itself decides how to render this.
            # GUI M1 Phase C: `traces --json` answers with a typed KUP error
            # envelope (CONFIG_AUTHORITY_REFUSED, D-7); text mode prints the
            # same message main() always printed. `evidence` (Run Cockpit v1.1): its KUP
            # (--json --kup-version) path answers the same typed envelope; its text commands
            # print the same message and exit 1 from _evidence_prelude, unchanged.
            ctx.obj['config_error'] = e
            return
        click.secho(f"Error loading configuration: {_user_error_text(e)}", fg="red", err=True)
        sys.exit(1)
    if ctx.invoked_subcommand not in ('doctor', 'traces', 'evidence'):
        # doctor configures its own logging: --production writes no log file.
        # traces configures its own too: its KUP (--json) read path never bootstraps logging (GUI M1 Phase C);
        # evidence likewise (_evidence_prelude bootstraps it for the text commands only).
        _bootstrap_logging(ctx.obj['config'])

    # No subcommand given: drop into the interactive session, same as bare
    # `python`/`node`/`claude` - but only on a real interactive terminal.
    # prompt_toolkit actively breaks on non-TTY input (garbled/hangs), and a
    # script or CI job that hits bare `kriya` by accident (a typo, a bad
    # pipeline) should fail fast with the usual help text, not hang waiting
    # on stdin forever - same TTY-safety judgment already used elsewhere in
    # this CLI (generate/fix's approval gates).
    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty():
            from kriya.repl import run_repl
            run_repl(ctx.obj.get('config_path'))
        else:
            click.echo(ctx.get_help())
        ctx.exit()

@main.command(name='kup-stdio', hidden=True)
@click.pass_context
def kup_stdio(ctx: click.Context) -> None:
    """Serve the allowlisted KUP read operations over stdin/stdout (newline-delimited JSON) from ONE long-lived process.

    GUI M5 transport for the desktop host; the one-shot `traces --json` / `evidence ... --json` commands remain and answer through the same
    operation implementation. Loads the configuration per request (kriya/kup/serve.py), so nothing about SECURITY_AUTHORITY is cached."""
    from kriya.kup.serve import run

    sys.exit(run(ctx.obj.get('config_path'), ctx.obj.get('trust_file')))


@main.command()
@click.option('--json', 'as_json', is_flag=True, help='Machine-readable identity (stdout carries only the JSON).')
def version(as_json: bool) -> None:
    """Print the Kriya version and the exact source it was built from.

    KRIYA-VERSION-001: the package version comes from the installed
    distribution's metadata; commit, tree and dirty come from the identity
    embedded when the wheel was built (never from git at run time). Without
    embedded provenance they are UNKNOWN, never guessed."""
    report = version_report()
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
        return
    click.echo(version_line(report))
    for key in ("version", "commit", "tree", "dirty", "build_provenance", "python", "install_path"):
        click.echo(f"  {key + ':':<18}{report[key]}")

@main.command()
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def completion(shell: str) -> None:
    """Print shell completion setup instructions for SHELL (bash/zsh/fish).

    Click (this CLI's underlying framework) already generates a working
    completion script for free via a magic env var - `kriya` itself needs no
    completion-specific code at all. This command exists purely for
    discoverability, since nothing else in the CLI surfaces that the
    capability is already there. Architectural add-on from a 2026-08-12 SME
    review."""
    if shell == "fish":
        eval_line = "_KRIYA_COMPLETE=fish_source kriya | source"
        rc_file = "~/.config/fish/completions/kriya.fish"
        install_cmd = f"_KRIYA_COMPLETE=fish_source kriya > {rc_file}"
    else:
        eval_line = f'eval "$(_KRIYA_COMPLETE={shell}_source kriya)"'
        rc_file = "~/.bashrc" if shell == "bash" else "~/.zshrc"
        install_cmd = f"echo '{eval_line}' >> {rc_file}"

    click.echo(f"# Run this once in your current shell to enable completion immediately:\n{eval_line}\n")
    click.echo(f"# To make it permanent, add it to {rc_file}:\n{install_cmd}")

@main.command()
@click.pass_context
def config(ctx: click.Context) -> None:
    """Display current Kriya configuration."""
    cfg: AppConfig = ctx.obj['config']
    click.echo(json.dumps(redact_value(cfg.model_dump(mode="json")), indent=2))

@main.command()
@click.option("--production", is_flag=True, help="Run the fail-closed production deployment preflight.")
@click.option("--json", "json_output", is_flag=True, help="Emit the production report as stable JSON.")
@click.pass_context
def doctor(ctx: click.Context, production: bool, json_output: bool) -> None:
    """Check Kriya platform health, directories, and LLM connection."""
    if json_output and not production:
        raise click.UsageError("--json is supported with --production")
    config_error = ctx.obj.get('config_error')
    if config_error is not None and not production:
        click.secho(f"Error loading configuration: {_user_error_text(config_error)}", fg="red", err=True)
        sys.exit(1)
    if production:
        if config_error is None:
            _bootstrap_logging(ctx.obj['config'], file_logging=False)
        from kriya.production_doctor import (
            config_load_failure_report,
            render_production_report,
            run_production_doctor,
        )

        if config_error is not None:
            report = config_load_failure_report(config_error)
        else:
            report = run_production_doctor(ctx.obj['config'], os.getcwd())
        if json_output:
            click.echo(json.dumps(report.to_dict(), sort_keys=True))
        else:
            click.echo(render_production_report(report))
        if not report.production_ready:
            ctx.exit(1)
        return

    cfg: AppConfig = ctx.obj['config']
    _bootstrap_logging(cfg)
    click.secho("=== Kriya Doctor ===", bold=True)
    
    # 1. Check directories
    click.echo("\nChecking directories:")
    from kriya.core.logging_setup import resolve_log_directory
    from kriya.core.state_paths import resolve_state_directory

    dirs = {
        "Plugins Directory": cfg.plugins.directory,
        "Skills Directory": cfg.paths.skills,
        "Memory Directory": cfg.paths.memory,
    }
    for name, resolver in (("Logs Directory", resolve_log_directory), ("State Directory (traces.db)", resolve_state_directory)):
        try:
            dirs[name] = resolver(cfg)[0]
        except ValueError as error:
            click.secho(f"  - {name}: [ERROR] {error}", fg="red")
    for name, path in dirs.items():
        resolved = os.path.abspath(path)
        exists = os.path.exists(resolved)
        status = click.style("EXISTS", fg="green") if exists else click.style("MISSING (will be created on run)", fg="yellow")
        click.echo(f"  - {name}: {resolved} [{status}]")
    # C-05 (S3): stores left in the directory every project used to share. Reported only; never read, adopted, migrated or deleted.
    from kriya.core.state_paths import legacy_shared_memory_stores

    legacy_stores = legacy_shared_memory_stores(cfg)
    if legacy_stores:
        click.secho(
            f"  - Legacy shared memory: {len(legacy_stores)} store file(s) from before per-project state remain and are IGNORED "
            "(they may mix several projects and record no owner):", fg="yellow")
        for legacy_store in legacy_stores:
            click.echo(f"      {legacy_store}")
        click.echo("    Run `kriya analyze` in a project to build its own index and `kriya learn` to re-teach it; delete these files when no longer needed.")

    errors_found = False

    # Diagnostic control-plane validation. Runtime enforcement remains in
    # the persistence/controller paths; doctor only makes the same state
    # visible to an operator.
    click.echo("\nChecking workspace/control plane:")
    workspace_path = os.getcwd()
    try:
        from kriya.context.workspace_identity import workspace_identity
        from kriya.control.persistence import (
            load_artifact_registry,
            load_contract_registry,
            load_control_state,
        )
        from kriya.core.llm import is_local_url
        from kriya.workflow.checkpoint import compute_base_commit, compute_tree_hash

        state = load_control_state(workspace_path)
        contracts = load_contract_registry(workspace_path)
        artifacts = load_artifact_registry(workspace_path)
        click.echo(f"  - Workspace identity: {workspace_identity(workspace_path)[:12]} [VALID]")
        click.echo(
            f"  - Controller: enabled={cfg.workflow_controller.enabled}, "
            f"mode={cfg.workflow_controller.mode}"
        )
        click.echo(f"  - ContractRegistry: {len(contracts.all_records())} record(s) [VALID]")
        click.echo(f"  - ArtifactRegistry: {len(artifacts.all_records())} record(s) [VALID]")
        if state is not None:
            mismatches = []
            current_base = compute_base_commit(workspace_path)
            current_tree = compute_tree_hash(workspace_path)
            if state.base_commit and current_base != state.base_commit:
                mismatches.append("base commit")
            if state.tree_hash and current_tree != state.tree_hash:
                mismatches.append("tree")
            if mismatches:
                click.secho(f"  - ControlState: DRIFT ({', '.join(mismatches)}) [WARNING]", fg="yellow")
            else:
                click.secho("  - ControlState: consistent [VALID]", fg="green")
        else:
            click.echo("  - ControlState: not initialized")
        if cfg.autonomy.egress_policy == "local_only" and not is_local_url(cfg.llm.base_url):
            click.secho("  - [ERROR] local_only is configured with a non-local LLM URL", fg="red")
            errors_found = True
        else:
            click.secho("  - LLM egress policy: local configuration [VALID]", fg="green")
        click.echo("  - Hard policy boundaries: enabled at authorized execution/write boundaries")
    except Exception as e:
        click.secho(f"  - [ERROR] control-plane validation failed: {e}", fg="red")
        errors_found = True

    # 2. Check local LLM connection
    # NOTE: LLMClient (kriya/core/llm.py) always talks to base_url via the
    # OpenAI-compatible wire protocol regardless of what llm.provider is set
    # to - that field is documentation-only ("OpenAI-compatible client; works
    # against Ollama, LM Studio, etc.", see user_guide.md). This check must
    # always run, not be gated on provider == "openai": a user who reasonably
    # sets provider to their actual backend's name (e.g. "ollama") would
    # otherwise get the platform's core connectivity check silently skipped
    # with no indication it never ran.
    click.echo("\nChecking LLM provider connectivity:")
    provider = cfg.llm.provider
    base_url = cfg.llm.base_url
    model = cfg.llm.model
    click.echo(f"  - Provider: {provider}")
    click.echo(f"  - Base URL: {redact_text(base_url)}")
    click.echo(f"  - Model: {model}")
    click.echo("  - Testing connection...")
    try:
        from kriya.core.llm import is_local_url

        if cfg.autonomy.egress_policy == "local_only" and not is_local_url(base_url):
            # PRD-012: never probe (or send the API key to) an endpoint the
            # egress policy refuses; the error is already reported above.
            raise RuntimeError("not probed: the endpoint is not local under local_only egress")
        url = f"{base_url.rstrip('/')}/models"
        req = urllib.request.Request(
            url=url,
            headers={"Authorization": f"Bearer {cfg.llm.api_key}"}
        )
        with urllib.request.urlopen(req, timeout=3.0) as response:
            status_code = response.getcode()
            content = response.read().decode('utf-8')
            data = json.loads(content)

        if status_code == 200:
            available_models = []
            if isinstance(data, dict) and "data" in data:
                available_models = [m.get("id") for m in data["data"] if isinstance(m, dict)]

            click.secho("  - [SUCCESS] Connected to local LLM server. Status code: 200", fg="green")
            if available_models:
                click.echo(f"  - Available models: {', '.join(available_models)}")
                if model in available_models:
                    click.secho(f"  - [SUCCESS] Model '{model}' is available on the server.", fg="green")
                else:
                    click.secho(f"  - [WARNING] Model '{model}' was not found in the list of available models: {available_models}", fg="yellow")
            else:
                click.echo("  - Connected successfully, but list of models was empty or couldn't be parsed.")
        else:
            click.secho(f"  - [WARNING] Connected to local server, but got status code {status_code}.", fg="yellow")
    except urllib.error.URLError as e:
        click.secho(redact_text(f"  - [ERROR] Could not connect to local LLM server at {base_url}: {e.reason}"), fg="red")
        click.echo("    Ensure your local LLM server (e.g. Ollama, LM Studio) is running and accessible.")
        errors_found = True
    except Exception as e:
        click.secho(redact_text(f"  - [ERROR] Connectivity test encountered an error: {e}"), fg="red")
        errors_found = True

    # 2.5. Check local Embedding connection
    click.echo("\nChecking Embedding provider connectivity:")
    embed_url = cfg.embedding.base_url
    embed_model = cfg.embedding.model
    click.echo(f"  - Base URL: {redact_text(embed_url)}")
    click.echo(f"  - Model: {embed_model}")
    click.echo("  - Testing connection...")

    try:
        import asyncio

        from kriya.memory.embedding import configured_client
        emb = asyncio.run(configured_client(cfg).get_embedding("test connectivity"))
        click.secho(f"  - [SUCCESS] Connected and successfully generated embedding of dimension {len(emb)}", fg="green")
    except Exception as e:
        click.secho(redact_text(f"  - [ERROR] Could not connect or failed to generate test embedding: {e}"), fg="red")
        click.echo("    Ensure your embedding provider (e.g. local Ollama) is running and model is pulled.")
        errors_found = True

    # 3. The HOST's Java/Maven tools (only when either is installed - not every Kriya project is Java-based, so finding neither is skipped, not an
    # error). A host diagnostic only (TOOLCHAIN-HOST-PROBE-AUTHORITY-001): Kriya compiles, tests and runs a project CONTAINED, under the JDK image
    # selected from the project's own build declaration, so neither host tool builds or runs a Kriya candidate and this section says nothing about
    # the JDK a run executes under. It still matters to the operator: a host 'mvn' can run on a different JVM than plain 'java' (a Homebrew mvn
    # defaults JAVA_HOME to its own, possibly newer, openjdk), which bites when the SAME project is built by hand outside Kriya.
    from kriya.tools.validate import check_java_toolchain
    toolchain = check_java_toolchain()
    if toolchain["java_found"] or toolchain["mvn_found"]:
        click.echo("\nChecking HOST Java/Maven tools (host diagnostic; contained Kriya runs do not use them):")
        if toolchain["java_found"]:
            click.echo(f"  - HOST 'java' resolves to JDK {toolchain['java_version']}")
        if toolchain["mvn_found"]:
            click.echo(f"  - HOST 'mvn' builds/runs against JDK {toolchain['mvn_java_version']}")
        if toolchain["mismatch"]:
            click.secho(
                f"  - [WARNING] HOST 'java' (JDK {toolchain['java_version']}) and HOST 'mvn' "
                f"(JDK {toolchain['mvn_java_version']}) resolve to DIFFERENT major "
                "versions. This affects builds you run by hand on this machine: JVM "
                "startup flags tuned for one may be invalid or fatal under the other "
                "(e.g. -Djava.security.manager=allow is a hard VM-startup error on 24+). "
                "It does NOT change a Kriya run: `generate`/`fix` build and run a Java "
                "project in the container image selected from the project's own "
                "declaration (pom.xml / build.gradle).",
                fg="yellow"
            )
        else:
            click.secho("  - [SUCCESS] No HOST version mismatch detected.", fg="green")

    # Optional, Java-only - a missing jdtls is never an error, just a
    # capability Kriya proceeds without (LSP grounding degrades cleanly to
    # today's behavior). Manual install only (e.g. `brew install jdtls`),
    # matching how mvn/java/Ollama are already treated - never auto-
    # downloaded. jdtls itself needs a modern JVM to RUN, separate from
    # whatever JDK the analyzed project targets - a real, previously-hit
    # pitfall elsewhere (a tool assuming "17+" here hit a silent LSP init
    # timeout in the wild) worth flagging explicitly rather than assuming
    # the reader already knows.
    from kriya.tools.lsp import JDTLS_MIN_JAVA_MAJOR_VERSION, find_jdtls
    jdtls_path = find_jdtls()
    click.echo("\nChecking optional LSP grounding (Java retry-loop diagnostics):")
    if jdtls_path:
        click.secho(f"  - [FOUND] jdtls at {jdtls_path}", fg="green")
        click.echo(
            f"    Note: jdtls itself needs JDK {JDTLS_MIN_JAVA_MAJOR_VERSION}+ to RUN - "
            "separate from whatever JDK your project targets."
        )
    else:
        click.echo("  - Not found on PATH - optional, generation proceeds without LSP grounding.")
        click.echo("    Install with `brew install jdtls` (or equivalent) to enable it.")

    if errors_found:
        click.echo()
        click.secho("One or more checks failed - see [ERROR] lines above.", fg="red", bold=True)
        sys.exit(1)

@main.command()
@click.pass_context
def repl(ctx: click.Context) -> None:
    """Start an interactive session - issue several commands in a row without
    restarting the CLI each time. Each command inside the session is the exact
    same 'kriya <command>' you'd run standalone (e.g. generate "goal" -y), just
    without the leading 'kriya' and with --config applied automatically."""
    from kriya.repl import run_repl
    run_repl(ctx.obj.get('config_path'))

@main.command()
@click.pass_context
def plugins(ctx: click.Context) -> None:
    """List loaded plugins and their lifecycle status."""
    cfg: AppConfig = ctx.obj['config']

    kernel = Kernel(config=cfg)
    pm = PluginManager(kernel=kernel, plugin_dir=cfg.plugins.directory)

    try:
        pm.discover_and_load(enabled_plugins=cfg.plugins.enabled)
        loaded = pm.list_plugins()
        if not loaded:
            click.echo("No plugins loaded.")
            return

        # Discovery (a successful __init__) only proves the plugin class exists
        # and constructs cleanly - it does NOT prove initialize() (where a plugin
        # actually registers its tools/listeners) succeeds. Every real call site
        # that uses plugins for real (tools list/execute, generate) calls
        # initialize() too, so this status command must actually attempt it as
        # well - otherwise a plugin that discovers fine but fails to initialize
        # would show here as if everything's fine while real usage breaks.
        async def run_status():
            await kernel.start()
            try:
                click.secho(f"=== Loaded Plugins ({len(loaded)}) ===", bold=True)
                results = await _initialize_plugins_tolerant(kernel, pm)
                for p in loaded:
                    err = results.get(p.name)
                    status = click.style("INITIALIZED", fg="green") if err is None else click.style(f"FAILED: {err}", fg="red")
                    click.echo(f"  - {p.name} (v{p.version}) [{status}]")
                return results
            finally:
                await pm.shutdown_all()
                await kernel.stop()

        results = asyncio.run(run_status())

        if any(err is not None for err in results.values()):
            sys.exit(1)
    except Exception as e:
        click.secho(f"Error loading plugins: {e}", fg="red")
        sys.exit(1)

@main.group(name="prompt")
def prompt_group() -> None:
    """Manage and render prompt templates."""
    pass

@prompt_group.command(name="render")
@click.argument('template_name')
@click.option('--var', '-v', multiple=True, help="Variables to pass to template in key=value format.")
@click.option('--template-dir', '-t', type=click.Path(exists=True, file_okay=False, dir_okay=True), help="Directory containing custom '<name>.jinja' templates, checked before the 4 built-in defaults (system_instructions, code_review, refactor, generate_code).")
def prompt_render(template_name: str, var: tuple, template_dir: Optional[str]) -> None:
    """Render a prompt template with variables."""
    vars_dict = {}
    for variable in var:
        if '=' in variable:
            k, v = variable.split('=', 1)
            vars_dict[k.strip()] = v.strip()
        else:
            click.secho(f"Invalid variable format '{variable}'. Expected 'key=value'.", fg="red")
            sys.exit(1)

    # PromptEngine has always supported a template_dir constructor arg for
    # custom '<name>.jinja' files (checked before the 4 built-in defaults),
    # but this was the only call site in the whole codebase and it never
    # passed one - confirmed via grep, and live: a real custom .jinja file on
    # disk was unreachable no matter what, with zero indication why. --var
    # already exists as a per-invocation option for this same command, so a
    # matching --template-dir option is the minimal fix that actually exposes
    # the existing capability, rather than a new persistent config field.
    pe = PromptEngine(template_dir=template_dir)
    try:
        rendered = pe.render(template_name, vars_dict)
        click.echo(rendered)
    except Exception as e:
        click.secho(f"Error: {e}", fg="red")
        sys.exit(1)

@prompt_group.command(name="generate")
@click.argument('description')
@click.pass_context
def prompt_generate(ctx: click.Context, description: str) -> None:
    """Generate an optimized code-generation prompt based on a high-level description.

    Prints the prompt to stdout and auto-saves it to .kriya/last_prompt.md,
    so you can review it before actually building anything:

    \b
      kriya prompt generate "a REST API for managing a todo list"
      kriya generate --file .kriya/last_prompt.md -y
    """
    cfg: AppConfig = ctx.obj['config']
    
    import asyncio

    from kriya.core.llm import LLMClient
    llm = LLMClient(cfg)
    
    system_prompt = (
        "You are an expert software developer and prompt engineer.\n"
        "Your task is to take a high-level description of an application or feature, and "
        "generate a highly optimized, precise, and structured prompt that can be used by an AI coding assistant "
        "(like Kriya) to generate the application correctly.\n"
        "The generated prompt should specify:\n"
        "- The exact technology stack and recommended versions.\n"
        "- The system architecture and files structure.\n"
        "- Edge cases, compiler configuration, and required quality gates / unit tests.\n"
        "- Directives to avoid common hallucinations.\n"
        "Output ONLY the optimized prompt itself, formatted cleanly in Markdown. Do not include introductory or concluding conversational filler."
    )
    
    # Streamed tokens go straight to stdout (nl=False) as they arrive - same
    # split as before still holds, since the banner/status chrome below stays
    # on stderr: `kriya prompt generate "x" | kriya generate -y` still gets a
    # clean goal on stdout, it just now arrives incrementally instead of all
    # at once after the model finishes (which, for a large local reasoning
    # model with no progress indication, could look indistinguishable from a
    # hang - confirmed live against a 27B model on a long prompt).
    def on_stream(token: str):
        click.echo(token, nl=False)
        sys.stdout.flush()

    async def run_gen():
        click.secho("Generating optimized prompt...", fg="cyan", err=True)
        click.secho("\n=== GENERATED DEVELOPER PROMPT ===\n", bold=True, fg="green", err=True)
        return await llm.complete(
            system_prompt=system_prompt,
            user_prompt=f"Create a developer prompt for: {description}",
            stream_callback=on_stream,
        )

    try:
        res = asyncio.run(_closing(llm, run_gen()))
        click.echo()

        # Inside `kriya repl` there's no shell pipe between two typed lines -
        # each dispatches independently and control returns to the prompt
        # afterward - so the stdout/stderr split above doesn't help a REPL
        # user chain this into a follow-up `generate` call. Auto-save to a
        # fixed, predictable path and reuse generate's EXISTING --file flag
        # (no new mechanism) rather than inventing REPL-specific reference
        # syntax for what is, deliberately, a single concrete use case.
        try:
            kriya_dir = os.path.join(os.getcwd(), ".kriya")
            os.makedirs(kriya_dir, exist_ok=True)
            saved_path = os.path.join(kriya_dir, "last_prompt.md")
            with open(saved_path, "w", encoding="utf-8") as f:
                f.write(res)
            click.secho(
                f"\nSaved to {os.path.relpath(saved_path)} - run: generate --file {os.path.relpath(saved_path)} -y",
                fg="blue", dim=True, err=True,
            )
        except Exception as e:
            # Don't claim a save that didn't happen - warn instead of silently
            # printing nothing, so the user isn't left wondering why the hint
            # they expected never showed up.
            click.secho(f"\n[WARNING] Could not auto-save the generated prompt to .kriya/last_prompt.md: {e}", fg="yellow", err=True)
    except Exception as e:
        click.secho(f"Failed to generate prompt: {e}", fg="red")
        sys.exit(1)

@main.group(name="tools")
def tools_group() -> None:
    """Manage and execute platform tools."""
    pass

@tools_group.command(name="list")
@click.pass_context
def tools_list(ctx: click.Context) -> None:
    """List all registered tools and their arguments schema."""
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()
    
    kernel = Kernel(config=cfg)
    pm = PluginManager(kernel=kernel, plugin_dir=cfg.plugins.directory)
    
    try:
        pm.discover_and_load(enabled_plugins=cfg.plugins.enabled)

        async def run_list():
            await kernel.start()
            try:
                # Tolerant, not initialize_all(): a plugin that fails to
                # initialize must not prevent every OTHER plugin's (or native/
                # MCP) tools from being listed - confirmed live with a
                # deliberately broken test plugin that this previously took
                # down tool listing entirely, not just its own tools.
                init_results = await _initialize_plugins_tolerant(kernel, pm)
                failed = [name for name, err in init_results.items() if err is not None]
                if failed:
                    click.secho(f"[WARNING] {len(failed)} plugin(s) failed to initialize - their tools are unavailable: {', '.join(failed)}", fg="yellow")

                tools = kernel.registry.list_components("tool")
                if not tools:
                    click.echo("No tools registered.")
                    return

                click.secho(f"=== Registered Tools ({len(tools)}) ===", bold=True)
                for tool_name in tools:
                    tool = kernel.registry.get("tool", tool_name)
                    click.secho(f"\n  - {tool.name}", bold=True, fg="cyan")
                    click.echo(f"    Description: {tool.description}")
                    click.echo(f"    Schema: {json.dumps(tool.arguments_schema.model_json_schema(), indent=4)}")
            finally:
                # try/finally, not calls at the end of the happy path: the
                # "No tools registered" early return and any exception raised
                # while listing tools used to skip this entirely, leaking any
                # real MCP subprocess servers kernel.start() spawned (they are
                # not reaped when this process exits - only kernel.stop() ->
                # MCPManager.shutdown_all() terminates them).
                await pm.shutdown_all()
                await kernel.stop()

        asyncio.run(run_list())
    except Exception as e:
        click.secho(f"Error: {e}", fg="red")
        sys.exit(1)

# W2-02 (result truth): the exit code of `kriya tools execute` agrees with the authoritative outcome. 0 = the tool ran and succeeded; 1 = the tool reported a failure (or another
# expected failure already reported with its own message: confirmation declined, workspace locked or unresolved, the start/completion not durably recorded); 2 = the tool's
# arguments failed validation; 4 = the tool's own authority/policy refused the call. Classified from the TYPED cause BaseTool.execute chains, never from a message.
_TOOLS_EXIT_TOOL_FAILED = 1
_TOOLS_EXIT_INVALID_ARGUMENTS = 2
_TOOLS_EXIT_REFUSED = 4


def _tools_execute_failure_exit_code(error: BaseException) -> int:
    from pydantic import ValidationError

    from kriya.policy.errors import PolicyDeniedError

    cause = error.__cause__
    if isinstance(cause, PolicyDeniedError):
        return _TOOLS_EXIT_REFUSED
    if isinstance(cause, ValidationError):
        return _TOOLS_EXIT_INVALID_ARGUMENTS
    return _TOOLS_EXIT_TOOL_FAILED


@tools_group.command(name="execute")
@click.argument('tool_name')
@click.argument('arguments_json', required=False)
@click.option('--yes', '-y', is_flag=True, help="Auto-approve execution of tools that require confirmation (e.g. shell).")
@click.pass_context
def tools_execute(ctx: click.Context, tool_name: str, arguments_json: Optional[str], yes: bool) -> None:
    """Execute a tool with JSON arguments."""
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()

    kernel = Kernel(config=cfg)
    pm = PluginManager(kernel=kernel, plugin_dir=cfg.plugins.directory)

    try:
        pm.discover_and_load(enabled_plugins=cfg.plugins.enabled)

        async def run_exec():
            await kernel.start()
            try:
                # Tolerant, not initialize_all(): an unrelated plugin failing
                # to initialize must not block execution of a specific,
                # explicitly-named tool that loaded fine.
                await _initialize_plugins_tolerant(kernel, pm)

                try:
                    tool = kernel.registry.get("tool", tool_name)
                except Exception as e:
                    logger.debug(f"Failed to resolve tool '{tool_name}': {e}")
                    click.secho(f"Tool '{tool_name}' not found.", fg="red")
                    sys.exit(1)

                args = json.loads(arguments_json) if arguments_json else {}

                if tool.requires_confirmation and not yes:
                    click.secho(f"\n[CONFIRMATION REQUIRED] Tool '{tool_name}' requires approval before execution.", fg="yellow")
                    click.echo(f"Arguments: {json.dumps(args, indent=2)}")
                    if not sys.stdin.isatty():
                        click.secho("Error: Non-TTY (piped) input detected. You must specify the '--yes' (-y) flag to auto-approve.", fg="red")
                        sys.exit(1)
                    if not click.confirm("Proceed with execution?"):
                        click.secho("Execution cancelled.", fg="yellow")
                        sys.exit(1)

                # PRD-006: a possibly-mutating direct tool call owns the
                # workspace through the same gateway as generate/fix, so it
                # can never run concurrently with a mutating Kriya run.
                outcome_exit = 0  # W2-02: set by a tool failure; applied only AFTER the run record's terminal transition is persisted
                try:
                    ownership = (
                        begin_mutating_run(os.getcwd())
                        if tool.mutates_workspace(args) else contextlib.nullcontext()
                    )
                    with ownership as run_context:
                        if run_context is not None:
                            # D1: STARTED is durable (temp write, file fsync, atomic replace, parent-directory fsync) BEFORE the effect. If it cannot be, the tool is NOT run.
                            try:
                                transition_mutating_run(
                                    run_context, RunLifecycle.RUNNING, durable=True,
                                    tool_execution={"tool": tool_name, "state": "started"},
                                )
                            except DurableWriteError as error:
                                click.secho(f"\n[TOOL NOT STARTED] The start of '{tool_name}' could not be recorded durably ({error}); nothing was run.", bold=True, fg="red")
                                sys.exit(1)
                        try:
                            result = await tool.execute(**args)
                        except Exception as ex:
                            click.secho(f"Execution failed: {ex}", fg="red")
                            outcome_exit = _tools_execute_failure_exit_code(ex)
                            if run_context is not None:
                                # A failed tool may still have written: its
                                # mutation is direct, never a commit transaction.
                                transition_mutating_run(
                                    run_context, RunLifecycle.FAILURE,
                                    commit_result="DIRECT_TOOL_EXECUTION",
                                    tool_execution={"tool": tool_name, "state": "failed"},
                                )
                        else:
                            if run_context is not None:
                                # D1: COMPLETED is durable BEFORE success is authoritative - the result is not printed, and nothing is reported as success, until it is. If it cannot be,
                                # the record still says "started": needs review, never retried automatically.
                                try:
                                    transition_mutating_run(
                                        run_context, RunLifecycle.SUCCESS, durable=True,
                                        commit_result="DIRECT_TOOL_EXECUTION",
                                        # S6 (C-02): the one explicitly requirements-free shape (run_record.REQUIREMENTS_FREE_SHAPES).
                                        requirement_truth=dict(NO_REQUIREMENT_SET_TRUTH_OF_TOOL_EXECUTION),
                                        tool_execution={"tool": tool_name, "state": "completed"},
                                    )
                                except DurableWriteError as error:
                                    click.secho(
                                        f"\n[NEEDS REVIEW] '{tool_name}' ran, but its completion could not be recorded durably ({error}). It is NOT reported as success and Kriya "
                                        "will not retry it or start another run over it: inspect what it did first.", bold=True, fg="red")
                                    sys.exit(1)
                            if isinstance(result, (dict, list)):
                                click.echo(json.dumps(result, indent=2))
                            else:
                                click.echo(result)
                except UncertainWorkspaceStateError as e:
                    click.secho(f"\n[Recovery Required] {e}", bold=True, fg="red")
                    sys.exit(1)
                except WorkspaceLockHeldError as e:
                    click.secho(f"\n[Workspace Locked] {e}", bold=True, fg="red")
                    sys.exit(1)
                if outcome_exit:
                    sys.exit(outcome_exit)
            finally:
                # try/finally so a bad --yes-less invalid-JSON arguments_json,
                # or any other exception before reaching the end of the happy
                # path, still terminates any real MCP subprocess servers
                # kernel.start() spawned - see the matching note in tools_list.
                await pm.shutdown_all()
                await kernel.stop()

        asyncio.run(run_exec())
    except Exception as e:
        click.secho(f"Execution failed: {e}", fg="red")
        sys.exit(1)

@main.group(name="context")
def context_group() -> None:
    """PRD-027: context-recall certification - does Kriya's retrieval deliver
    the evidence a task needs, independently of any model."""
    pass


@context_group.command(name="certify")
@click.option("--json", "as_json", is_flag=True, help="Print the certification record as JSON.")
@click.pass_context
def context_certify(ctx: click.Context, as_json: bool) -> None:
    """Run the version-controlled recall/precision benchmark against the
    configured embedding model and record the result outside the workspace.
    Never calls a chat model. Exit 0 only when every class target and the
    precision target are met."""
    import asyncio

    from kriya.memory.vector import OllamaEmbeddingClient
    from kriya.workflow.context_certification import (
        EMBEDDER_CONFIGURED,
        embedding_runtime_identity,
        run_certification,
        save_certification,
    )

    cfg = _model_cfg(ctx)
    runtime = embedding_runtime_identity(cfg)
    if runtime == "unavailable":
        click.secho(
            f"Error: the exact runtime identity of embedding model {cfg.embedding.model} cannot be "
            "proven (not served, or not a local exact runtime) - a certification must bind to it.",
            fg="red", err=True,
        )
        sys.exit(1)
    client = OllamaEmbeddingClient(
        base_url=cfg.embedding.base_url, model=cfg.embedding.model, egress_policy=cfg.autonomy.egress_policy,
    )
    report = asyncio.run(run_certification(
        cfg, embedding_client=client, embedder=EMBEDDER_CONFIGURED, embedding_runtime=runtime,
    ))
    path = save_certification(cfg, report)
    data = report.to_dict()
    if as_json:
        click.echo(json.dumps({**data, "record_path": path}, indent=2, sort_keys=True))
    else:
        click.echo(f"=== Context-recall certification ({data['identity']['suite_version']}) ===")
        for name, entry in data["classes"].items():
            marker = "PASS" if entry["passed"] else "FAIL"
            misses = ", ".join(f"{reason}={count}" for reason, count in sorted(entry["misses"].items()))
            click.echo(
                f"[{marker}] {name}: {entry['hits']}/{entry['golden']} recall {entry['recall']} "
                f"(target {entry['target']}){' - ' + misses if misses else ''}"
            )
        click.echo(f"precision {data['precision']} (target {data['precision_target']})")
        click.echo(f"CERTIFIED={str(data['certified']).lower()}  record: {path}")
    sys.exit(0 if data["certified"] else 1)


@main.group(name="model")
def model_group() -> None:
    """PRD-013/014: exact model runtime identity and protocol qualification.
    A model name is never a qualification: `qualify` runs the protocol cases
    against the exact served runtime and records the evidence outside the
    workspace; `status` shows whether each production role's models are
    currently qualified."""
    pass


def _model_cfg(ctx: click.Context) -> AppConfig:
    config_error = ctx.obj.get('config_error')
    if config_error is not None:
        click.secho(f"Error loading configuration: {_user_error_text(config_error)}", fg="red", err=True)
        sys.exit(1)
    return ctx.obj['config']


def _resumed_model_routes(workspace: Optional[str], resume: bool, resume_id: Optional[str],
                          milestone_plan: Optional[str] = None) -> Optional[dict]:
    """PRD-019: the routes recorded by the run a resume continues, or None
    (nothing to resume, or recorded before routing). Only that run's own
    checkpoints count, the way the engine selects them
    (plan_executor.select_work_unit_checkpoint): ``resume_id``'s checkpoint;
    for ``--from-milestones``, the newest checkpoint of that plan's
    milestone group; for a direct goal, the newest direct-run checkpoint.
    A newer checkpoint of another run in the workspace never lends its
    routes."""
    if not (resume or resume_id) or not workspace:
        return None
    from kriya.workflow.checkpoint import list_checkpoints, load_checkpoint

    workspace = os.path.abspath(workspace)
    try:
        if resume_id:
            checkpoint = load_checkpoint(workspace, resume_id)
        else:
            group = None
            if milestone_plan:
                with open(milestone_plan, "r", encoding="utf-8") as handle:
                    group = json.load(handle).get("group_id")
            own = [item for item in list_checkpoints(workspace)
                   if (item.get("milestone_group_id") == group if milestone_plan
                       else not item.get("milestone_group_id"))]
            checkpoint = max(own, key=lambda item: item.get("saved_at", 0)) if own else None
    except Exception as error:  # the engine reports an unreadable checkpoint or plan itself
        logger.warning("Could not read the checkpoint to resume for its model routes: %s", error)
        return None
    return (checkpoint or {}).get("model_routes")


def _stop_reason(res: Dict[str, Any]) -> str:
    """The typed stop's own reason, from the result contract that carries it: a single unit's ``environment_failure``, or an enforce run's
    ``terminal_cause`` (kriya/workflow/enforce_loop.py, set from the stopping unit's typed stop for the same ``failure_category``).
    B1-RUN4-CLI-STOP-REASON-001 (MEASURED, B1 run 4): the display read ``res['environment_failure']`` from an enforce result, which carries the
    reason only in ``terminal_cause``; the KeyError replaced the authoritative regression_unattributed result. A result that names a category
    but carries neither field is malformed and is said so, never shown as an empty reason."""
    reason = res.get("environment_failure")
    if isinstance(reason, str) and reason:
        return reason
    cause = res.get("terminal_cause")
    if isinstance(cause, dict) and cause.get("failure_category") == res.get("failure_category"):
        reason = cause.get("reason")
        if isinstance(reason, str) and reason:
            return reason
    return (f"STOP_REASON_MISSING: the result names failure category {res.get('failure_category')!r} but carries no stop reason "
            "(neither environment_failure nor a matching terminal_cause) - a malformed result; see the run trace")


def _print_terminal_diagnostics(res: Dict[str, Any]) -> None:
    """REPAIR-DELIVERY-FEEDBACK-001: before the stop's own category block (which follows), what the run still had open - the unresolved
    application findings, then the repairs refused before they touched the candidate. A single unit's ``terminal_diagnostics`` or an
    enforce run's ``terminal_cause.diagnostics``. Live-7 printed only the model-route stop and its llm_chain advice."""
    from kriya.workflow.outcome import render_terminal_diagnostics

    diagnostics = res.get("terminal_diagnostics")
    cause = res.get("terminal_cause")
    if not diagnostics and isinstance(cause, dict):
        diagnostics = cause.get("diagnostics")
    if not diagnostics:
        return
    findings = bool(diagnostics.get("open_findings"))
    text = render_terminal_diagnostics({**diagnostics, "stop": None})
    click.secho(f"\n[{'APPLICATION FINDING STILL OPEN' if findings else 'REPAIRS REFUSED'}]\n{text}\n"
                + ("The stop reported below ended the run while this finding was still being repaired; it is an application "
                   "defect in the candidate, not only a model-route or environment problem." if findings else ""),
                fg="yellow", bold=True)


def _echo_admission_refusal(res: Dict[str, Any]) -> None:
    """The typed pre-model refusals (GOAL_INSUFFICIENT_FOR_VERIFICATION, VERIFICATION_AUTHORITY_UNAVAILABLE,
    VERIFICATION_AUTHORITY_REQUIRED with its authority requests). BACKEND-READINESS-004: printed whether or
    not any file was written - a refusal before the first model call writes none, and used to show only
    "No files written" in terminal mode (the --json result always carried the detail)."""
    if res.get("failure_category") == "goal_insufficient_for_verification":
        click.secho(
            f"\n[GOAL INSUFFICIENT FOR VERIFICATION] {_stop_reason(res)}\n"
            "Nothing was generated and no model was called: the goal does not establish what must be "
            "verified (an undecidable statement, or no determinate claim at all). Clarify the statement "
            "named above.",
            fg="yellow", bold=True
        )
    if res.get("failure_category") == "verification_authority_unavailable":
        click.secho(
            f"\n[VERIFICATION AUTHORITY UNAVAILABLE] {_stop_reason(res)}\n"
            "Nothing was generated and no model was called: a bound verification authority cannot run "
            "under Kriya's containment in this environment (containment or toolchain unavailable, its "
            "acquisition phase failed, or it timed out), so no candidate could ever be judged.",
            fg="yellow", bold=True
        )
    if res.get("failure_category") == "verification_authority_required":
        click.secho(
            f"\n[VERIFICATION AUTHORITY REQUIRED] {_stop_reason(res)}\n"
            "Nothing was generated and no model was called: the goal is clear, but a mandatory "
            "requirement has no deterministic authority Kriya could verify it with, so success could "
            "never be reached. Supply one of the acceptable authorities named above (an acceptance file "
            "with --acceptance, an approval with --acceptance-approval, or a sealed verification "
            "authority with --verification-authority), or restate it in an accepted form.",
            fg="yellow", bold=True
        )
        requests = res.get("authority_requests") or []
        if requests:
            # BACKEND-READINESS-004 (D2): what must be proven, per claim, and the cheapest way to supply it.
            click.secho(f"\n[AUTHORITY REQUESTS] {len(requests)} uncovered claim(s)"
                        + (f" - sealed at {res['authority_requests_path']}" if res.get("authority_requests_path") else "")
                        + " (a request proposes authority; only you seal it):", fg="yellow", bold=True)
            for request in requests:
                click.secho(f"  {request['requirement_id']} / {request['claim']}"
                            f"{' ' + request['strength'] if request.get('strength') else ''}: "
                            f"prove {request['must_prove']}\n    why insufficient: {request['why_insufficient']}\n"
                            f"    cheapest safe closer: {request['cheapest_safe_closer']}\n"
                            f"    accepted: {'; '.join(request['acceptable_authorities'])}", fg="yellow")


def _echo_final_review_refusal(res: Dict[str, Any]) -> None:
    """PROMPT-BUDGET-FIT-001C: gates passed but the final review was refused
    before inference. Not a success, and never reported as unapplied or
    rolled back."""
    refusal = res["final_review_refusal"]
    click.secho("Quality Gates: PASSED - run NOT successful (final review not performed)", bold=True, fg="red")
    files = ", ".join(res.get("files") or [])
    if refusal.get("candidate_applied"):
        committed = refusal.get("committed_work_units")
        where = f" and committed ({', '.join(committed)})" if committed else ""
        click.echo(f"Files applied to workspace{where}, not rolled back: {files}")
    else:
        click.echo(f"Files not applied to workspace: {files}")
    click.secho(f"[FINAL REVIEW REFUSED] {refusal.get('detail')}", fg="yellow", bold=True)
    click.echo(f"Failure category: {res.get('failure_category')}")


def _workflow_config(cfg: AppConfig, *, resume: bool = False, resume_id: Optional[str] = None,
                     workspace: Optional[str] = None, milestone_plan: Optional[str] = None) -> AppConfig:
    """The configuration a workflow command (generate, fix, proposal
    execution) runs with, decided before any model call.

    PRD-019: with model_policy.routing enabled, each routed role is bound to
    its chosen candidate (a routed copy; the loaded configuration is not
    changed) and the plan travels with it for the run's model.route events;
    a frozen route that no longer holds refuses the command. Routes are
    sticky within a run: a resume replays the routes its checkpoint
    recorded (never re-routing on a metrics table that changed since) and is
    refused (ROUTE_RESUME_MISMATCH) when one no longer holds.
    PRD-018: when model_policy.independent_roles requires roles to run on a
    runtime distinct from the Developer's, it is checked on the routed
    configuration and the command is refused if the exact runtimes do not
    show it."""
    if cfg.model_policy.routing.mode != "off":
        from kriya.core.model_routing import RoutingError, apply_routes, plan_routes

        try:
            plan = plan_routes(cfg, resume_routes=_resumed_model_routes(workspace, resume, resume_id,
                                                                        milestone_plan))
        except RoutingError as error:
            click.secho(f"[{error.reason_code}] model routing refused this run: {error}", fg="red", err=True)
            sys.exit(1)
        routed = apply_routes(cfg, plan)
        if routed is cfg:
            routed = cfg.model_copy(deep=True)
        routed._routing_plan = plan
        for decision in plan.decisions.values():
            click.secho(f"Model route: {decision.role} -> {decision.model} ({decision.source}: {decision.reason})",
                        fg="cyan", err=True)
        cfg = routed
    from kriya.agents.response_protocol import STRUCTURED, developer_response_protocol

    if cfg.runtime_profile == "production" and developer_response_protocol(cfg) != STRUCTURED:
        # FILE-INTEGRITY-CONTRACT-001: the legacy markers have no payload
        # terminator; production never runs them as if equivalent.
        click.secho("[RESPONSE_PROTOCOL_NOT_PRODUCTION] runtime_profile: production requires "
                    "autonomy.developer_response_protocol: structured (legacy_strict is compatibility-only).",
                    fg="red", err=True)
        sys.exit(1)
    if cfg.model_policy.independent_roles:
        from kriya.core.role_metrics import ROLE_INDEPENDENCE_REQUIRED, independence_violations, role_runtimes

        violations = independence_violations(cfg, role_runtimes(cfg))
        if violations:
            click.secho(f"[{ROLE_INDEPENDENCE_REQUIRED}] model_policy.independent_roles is not met:", fg="red",
                        err=True)
            for violation in violations:
                click.secho(f"  - {violation}", fg="red", err=True)
            sys.exit(1)
    return _admit_model_bindings(cfg, workspace)


def _admit_model_bindings(cfg: AppConfig, workspace: Optional[str]) -> AppConfig:
    """C-09 (S1; owner ruling 7): the run owns production admission. Under
    runtime_profile: production the command is refused (MODEL_BINDING_NOT_QUALIFIED)
    unless every role's every dispatchable binding (the routed configuration's
    primary, chains and role bindings, each inference identity) is QUALIFIED
    for its exact runtime - before the engine is built or any model is called.
    The decision travels with the configuration for the run's model.admission
    event. Outside production nothing is assessed here (the run records it)."""
    from kriya.core.model_qualification import (
        MODEL_BINDING_INCOMPATIBLE,
        ModelAdmissionError,
        admission_caution_message,
        admission_enforced,
        admit_run,
    )

    if not admission_enforced(cfg):
        return cfg
    try:
        decision = admit_run(cfg, workspace_root=workspace)
    except ModelAdmissionError as refusal:
        incompatible = refusal.reason_code == MODEL_BINDING_INCOMPATIBLE
        click.secho(f"[{refusal.reason_code}] model admission refused this run:", fg="red", err=True)
        for item in refusal.details["refused"]:
            identity = f" ({item['identity']} identity)" if item.get("identity") else ""
            why = item.get("admission_reasons") if incompatible else item.get("reasons")
            reasons = f": {'; '.join(why)}" if why else ""
            click.secho(f"  - {item['role']}: {item['model']}{identity} is {item['status']}{reasons}", fg="red",
                        err=True)
        click.secho(("Choose another model, or start its server" if incompatible
                     else "Qualify each exact runtime with `kriya model qualify --model <model>`")
                    + "; nothing was sent to a model.", fg="red", err=True)
        sys.exit(1)
    caution = admission_caution_message(decision)
    if caution:   # MODEL-QUALIFICATION-ADVISORY-001: admitted, and the person is told what is not known about the model
        click.secho(caution, fg="yellow", err=True)
    admitted = cfg.model_copy(deep=True) if getattr(cfg, "_routing_plan", None) is None else cfg
    admitted._model_admission = decision
    return admitted


@model_group.command(name="metrics")
@click.option("--json", "json_output", is_flag=True, help="Emit the aggregated table as JSON.")
@click.option("--write-table", "write_table", is_flag=True,
              help="Also write it as the routing table model_policy.routing reads (PRD-019; runs never write it).")
@click.pass_context
def model_metrics(ctx: click.Context, json_output: bool, write_table: bool) -> None:
    """Per-role model metrics aggregated over the finished runs in traces.db.

    One row per (role, model, exact runtime): calls, protocol and schema
    failures, latency and tokens, and for the Developer its attempts,
    first-pass successes and the retries its failed attempts triggered.
    Observations only: deterministic gate outcomes remain the only
    verification evidence (PRD-018)."""
    from kriya.core.role_metrics import aggregate_role_metrics, runs_with_role_metrics
    from kriya.core.state_paths import trace_db_path

    cfg = _model_cfg(ctx)
    table = aggregate_role_metrics(runs_with_role_metrics(trace_db_path(cfg)))
    if write_table:
        from kriya.core import model_routing

        path = model_routing.routing_table_path(cfg)
        model_routing.write_table(path, table)
        click.secho(f"Routing table written: {path} (digest {table['digest'][:12]})", fg="green", err=True)
    if json_output:
        click.echo(json.dumps(table, indent=2, sort_keys=True))
        return
    click.secho(f"Per-role model metrics over {len(table['runs'])} run(s) (table {table['digest'][:12]})", bold=True)
    if not table["rows"]:
        click.echo("  No run has recorded per-role metrics yet.")
    for row in table["rows"]:
        runtime = row["runtime_digest"][:12] if row["runtime_exact"] else "unverified runtime"
        line = (f"  {row['role']:<16} {row['model']:<28} {runtime:<18} calls={row['calls']} "
                f"protocol_failures={row['protocol_failures']} schema_failures={row['schema_failures']} "
                f"latency={row['latency_seconds']:.1f}s tokens={row['prompt_tokens']}+{row['completion_tokens']}")
        if row["attempts"]:
            line += (f" attempts={row['attempts']} passed={row['attempts_passed']} "
                     f"first_pass={row['first_pass_successes']}/{row['first_pass_runs']} "
                     f"retries_triggered={row['retries_triggered']}")
        click.echo(line)


@model_group.command(name="routes")
@click.option("--json", "json_output", is_flag=True, help="Emit the route decisions as JSON.")
@click.option("--freeze", "freeze_path", type=click.Path(dir_okay=False), default=None,
              help="Write these decisions as a frozen route table (for model_policy.routing.mode: frozen).")
@click.pass_context
def model_routes(ctx: click.Context, json_output: bool, freeze_path: Optional[str]) -> None:
    """Show the evidence-based route of every role in model_policy.routing.roles
    (PRD-019): each candidate's evidence, every rejection reason and the final
    route. Runs nothing; shows the evidence decision even while routing is
    off (in frozen mode, the replayed routes)."""
    from kriya.core.model_routing import RoutingError, frozen_routes_from, plan_routes, write_table

    cfg = _model_cfg(ctx)
    mode = "frozen" if cfg.model_policy.routing.mode == "frozen" else "evidence"
    try:
        plan = plan_routes(cfg, mode=mode)
        frozen = frozen_routes_from(plan) if freeze_path else None
    except RoutingError as error:
        click.secho(f"[{error.reason_code}] {error}", fg="red", err=True)
        ctx.exit(1)
        return
    if frozen is not None:
        write_table(os.path.abspath(freeze_path), frozen)
        click.secho(f"Frozen route table written: {os.path.abspath(freeze_path)}", fg="green", err=True)
    events = plan.to_events()
    if json_output:
        click.echo(json.dumps({"mode": mode, "table_digest": plan.table_digest, "routes": events},
                              indent=2, sort_keys=True))
        return
    if not events:
        click.echo("No role is listed in model_policy.routing.roles.")
    for decision in events:
        click.secho(f"  {decision['role']:<16} -> {decision['model']}  ({decision['source']}: {decision['reason']})",
                    bold=True)
        for rejected in decision["rejected"]:
            click.echo(f"      rejected {rejected['model']}: {'; '.join(rejected['reasons'])}")


@model_group.command(name="fingerprint")
@click.option("--model", "model_name", default=None, help="Model to fingerprint (default: llm.model).")
@click.option("--json", "json_output", is_flag=True, help="Emit the fingerprint as JSON.")
@click.pass_context
def model_fingerprint(ctx: click.Context, model_name: Optional[str], json_output: bool) -> None:
    """Show the exact runtime fingerprint of a configured model."""
    from kriya.core.model_runtime import resolve_configured_model_runtime

    cfg = _model_cfg(ctx)
    fingerprint = resolve_configured_model_runtime(cfg, model_name, fresh=True)
    record = fingerprint.to_dict()
    if json_output:
        click.echo(json.dumps(record, indent=2, sort_keys=True))
    else:
        click.secho(f"Model runtime: {fingerprint.alias}", bold=True)
        for key in sorted(record):
            click.echo(f"  {key}: {record[key]}")
    if not fingerprint.exact:
        ctx.exit(1)


@model_group.command(name="pin")
@click.option("--model", "model_name", default=None, help="Model to pin (default: llm.model).")
@click.option("--dry-run", is_flag=True, help="Show the derived model and its parameters; create nothing.")
@click.option("--json", "json_output", is_flag=True, help="Emit the pin as JSON.")
@click.pass_context
def model_pin(ctx: click.Context, model_name: Optional[str], dry_run: bool, json_output: bool) -> None:
    """Serve a model with its binding's server-only settings (PROVIDER-CONTRACT-001).

    Settings a request cannot carry (context window, top_k, ...) are fixed in
    a derived, content-named model on the local runtime. Only values the
    binding itself declares are pinned. The configuration is not changed:
    point the binding at the printed model name, then qualify it."""
    from kriya.core.inference_runtime import runtime_for_binding
    from kriya.core.model_runtime import binding_object, requested_context_window
    from kriya.core.provider_contract import ProviderContractError

    cfg = _model_cfg(ctx)
    model = model_name or cfg.llm.model
    binding = binding_object(cfg, model)
    if binding is None:
        raise click.ClickException(f"{model} is not bound by this configuration")
    adapter = runtime_for_binding(binding)
    extra_body = getattr(binding, "extra_body", None) or None
    try:
        pin = adapter.pin_served_configuration(
            base_url=getattr(binding, "base_url", None) or cfg.llm.base_url, model=model, extra_body=extra_body,
            requested_context_window=requested_context_window(extra_body, getattr(binding, "context_window", None),
                                                              adapter),
            api_key=getattr(binding, "api_key", None) or cfg.llm.api_key, create=not dry_run)
    except ProviderContractError as error:
        raise click.ClickException(str(error)) from error
    if json_output:
        click.echo(json.dumps(pin, indent=2, sort_keys=True))
        return
    click.secho(f"{'Would create' if dry_run else 'Created'} {pin['model']} from {pin['base_model']}", bold=True)
    for name, value in sorted(pin["parameters"].items()):
        click.echo(f"  PARAMETER {name} {value}")
    click.echo(f"Set this binding's model to {pin['model']}, then run: kriya model qualify --model {pin['model']}")


@model_group.command(name="qualify")
@click.option("--model", "model_name", default=None, help="Model to qualify (default: llm.model).")
@click.option("--case", "cases", multiple=True, help="Run only these capability cases (repeatable).")
@click.option("--json", "json_output", is_flag=True, help="Emit the qualification record as JSON.")
@click.option("--out", "out_path", type=click.Path(dir_okay=False), default=None,
              help="Also write the record (JSON) to this file, e.g. for a handover.")
@click.option("--context-window", "context_window", type=click.IntRange(min=1024), default=None,
              help="Qualify the model at this num_ctx instead of its configured one: a larger context tier the "
                   "adaptive budget policy may then select (it must also pass context_capacity).")
@click.option("--role", "route_role", default=None,
              help="Qualify a model_policy.routing candidate exactly as it runs when routed to this role "
                   "(PRD-019: a runtime's identity depends on the binding it is placed in).")
@click.pass_context
def model_qualify(ctx: click.Context, model_name: Optional[str], cases: tuple, json_output: bool,
                  out_path: Optional[str], context_window: Optional[int], route_role: Optional[str]) -> None:
    """Run the protocol qualification cases against the exact served runtime.

    The record is keyed by the runtime fingerprint plus the inference
    settings the model is called with (temperature, reasoning flag,
    reasoning_effort, sampling options: MODEL-QUAL-IDENTITY-001) and stored
    outside the workspace (~/.kriya/qualifications, or
    KRIYA_QUALIFICATION_HOME). It becomes stale when the runtime, those
    settings, Kriya's protocol adapter or the qualification policy changes.
    When the configured roles call the model with different settings, each
    distinct settings identity is qualified in turn. With --context-window
    the runtime is the same model at that num_ctx (a different fingerprint);
    context_capacity then sends one near-window request, which loads the
    model at that size."""
    from kriya.core.inference_settings import role_inference_identities
    from kriya.core.model_qualification import (
        CAPABILITIES,
        QualificationArtifactChangedError,
        QualificationError,
        record_policy_digest,
        role_models,
        run_qualification,
        save_record,
    )

    cfg = _model_cfg(ctx)
    _bootstrap_logging(cfg, file_logging=False)
    target = model_name or cfg.llm.model
    if route_role:
        from kriya.core.model_routing import place_candidate

        candidate = next((c for c in cfg.model_policy.routing.candidates if c.model == model_name), None)
        if candidate is None:
            raise click.UsageError(f"--role needs --model to name a model_policy.routing candidate; {model_name!r} is not")
        cfg = place_candidate(cfg, route_role, candidate)
        identities = {settings.digest: (settings, [route_role if label == "normal" else f"{route_role} ({label})"])
                      for label, settings in role_inference_identities(cfg, route_role, target)}
    else:
        identities = {}
        users = [role for role, models in role_models(cfg).items()
                 if any(m.casefold() == target.casefold() for m in models)] or ["developer"]
        for role in users:
            # Including a Developer's differing retry-temperature identity.
            for label, settings in role_inference_identities(cfg, role, target):
                identities.setdefault(settings.digest, (settings, []))[1].append(
                    role if label == "normal" else f"{role} ({label})")
    unknown = sorted(set(cases) - set(CAPABILITIES))
    if unknown:
        raise click.UsageError(f"unknown case(s) {unknown}; known: {', '.join(CAPABILITIES)}")

    def progress(result) -> None:
        if not json_output:
            color = {"PASS": "green", "FAIL": "red"}.get(result.status, "yellow")
            click.secho(f"  {result.capability:<28} {result.status:<11} {result.elapsed_seconds:>7.2f}s", fg=color)
            if result.status != "PASS" and result.evidence.get("policy"):
                # QUAL-CONFIG-001: the policy that controlled a non-PASS
                # verdict, next to what the endpoint reported.
                used = result.evidence["policy"]
                controls = ", ".join(f"{key}={value}" for key, value in used.items() if key != "source")
                sent = result.evidence.get("max_tokens")
                click.secho(f"      policy: {controls} ({used.get('source', 'model_qualification')})"
                            f"{f'; sent max_tokens={sent}' if sent is not None else ''}"
                            f"; finish_reason={result.evidence.get('finish_reason')}", fg=color)

    records = []
    artifact_changed: Optional[QualificationArtifactChangedError] = None
    for settings, roles in identities.values():
        if not json_output:
            window_note = f" at num_ctx {context_window}" if context_window else ""
            click.secho(f"Qualifying {target}{window_note} for {', '.join(roles)} "
                        f"(inference settings {settings.digest}: temperature={settings.temperature}, "
                        f"reasoning={settings.reasoning}, extra_body={settings.extra_body_json}) ...", bold=True)
        try:
            record = asyncio.run(run_qualification(cfg, target, only=cases or None, progress=progress,
                                                   context_window=context_window, settings=settings))
        except QualificationArtifactChangedError as error:
            # QUALIFICATION-ARTIFACT-STABILITY-001: fail closed. The diagnostic
            # (baseline, every identity observation, cases attributed before
            # the change) goes to stderr and becomes the --out artifact below;
            # never into the qualification store, where it could be read as
            # authority. Identities qualified before this one keep their records.
            click.secho(str(error), fg="red", err=True)
            click.echo(json.dumps(error.diagnostic, indent=2, sort_keys=True), err=True)
            artifact_changed = error
            break
        except QualificationError as error:
            click.secho(str(error), fg="red", err=True)
            ctx.exit(1)
            return
        record["roles"] = roles
        if cases:
            record["partial"] = True
        path = None if cases else save_record(record, workspace_root=os.path.realpath(os.getcwd()))
        records.append(record)
        if not json_output:
            click.echo(f"\nSummary: {record['summary']}  measured limits: {record['measured_limits']}")
            click.echo(f"Runtime fingerprint: {record['fingerprint_digest']}")
            click.echo(f"Qualification identity: {record['qualification_identity']}")
            click.echo(f"Qualification policy: {record_policy_digest(record)} (model_qualification)")
            env = record.get("environment") or {}
            click.echo(f"Execution environment: {env.get('digest')} ({env.get('os')}/{env.get('architecture')}, "
                       f"{env.get('accelerator_backend')} {env.get('accelerator_model')}, "
                       f"{env.get('system_memory_class_gib')} GiB class, {env.get('inference_runtime')}; "
                       f"exact={env.get('exact')}) - capacity evidence counts only here")
            click.echo(f"Record: {path}" if path else "Partial run (--case): not saved as a qualification record.")
    if artifact_changed is not None:
        output: Any = artifact_changed.diagnostic
    else:
        output = records[0] if len(records) == 1 else {"records": records}
    if out_path:
        with open(out_path, "w", encoding="utf-8") as stream:
            json.dump(output, stream, indent=2, sort_keys=True)
    if artifact_changed is not None:
        ctx.exit(1)
        return
    if json_output:
        click.echo(json.dumps(output, indent=2, sort_keys=True))


@model_group.command(name="status")
@click.option("--json", "json_output", is_flag=True, help="Emit the per-role assessment as JSON.")
@click.pass_context
def model_status(ctx: click.Context, json_output: bool) -> None:
    """Show each production role's models, exact runtimes and qualification."""
    from kriya.core.execution_environment import environment_for_fingerprint
    from kriya.core.inference_settings import role_inference_identities
    from kriya.core.model_qualification import QUALIFIED, assess, policy_digest_for, required_capabilities, role_models
    from kriya.core.model_runtime import resolve_configured_model_runtime

    cfg = _model_cfg(ctx)
    report: Dict[str, Any] = {}
    all_qualified = True
    for role, models in role_models(cfg).items():
        report[role] = []
        for model in models:
            runtime = resolve_configured_model_runtime(cfg, model, fresh=True)
            for label, settings in role_inference_identities(cfg, role, model):
                assessment = assess(runtime, required_capabilities(cfg, role, model), settings=settings,
                                    workspace_root=os.path.realpath(os.getcwd()),
                                    policy_digest=policy_digest_for(cfg))
                all_qualified &= assessment.status == QUALIFIED
                report[role].append({"model": model, "identity": label, "exact": runtime.exact,
                                     "inference_settings": settings.to_dict(),
                                     "execution_environment": environment_for_fingerprint(runtime).to_dict(),
                                     **assessment.to_dict()})
    if json_output:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        for role, entries in report.items():
            for entry in entries:
                color = "green" if entry["status"] == QUALIFIED else "red"
                label = "" if entry["identity"] == "normal" else f" ({entry['identity']})"
                click.secho(f"  {role:<16} {entry['model'] + label:<40} {entry['status']}", fg=color)
                for reason in entry["reasons"]:
                    click.echo(f"      - {reason}")
    if not all_qualified:
        ctx.exit(1)


@model_group.command(name="certification")
@click.option("--json", "json_output", is_flag=True, help="Emit the certification status as JSON.")
@click.pass_context
def model_certification(ctx: click.Context, json_output: bool) -> None:
    """PRD-035: is the configured Developer identity live-certified? CURRENT
    only for the exact runtime, inference settings, execution environment and
    case set a passing matrix (scripts/certify_model.sh) certified; exit 1
    otherwise."""
    from kriya.core.execution_environment import environment_for_fingerprint
    from kriya.core.inference_settings import role_inference_settings
    from kriya.core.model_certification import CURRENT, CertificationKey, certification_status
    from kriya.core.model_runtime import resolve_configured_model_runtime

    cfg = _model_cfg(ctx)
    model = cfg.llm.model
    runtime = resolve_configured_model_runtime(cfg, model, fresh=True)
    key = CertificationKey(
        model=model, runtime_digest=runtime.digest,
        inference_settings_digest=role_inference_settings(cfg, "developer", model).digest,
        environment_digest=environment_for_fingerprint(runtime).digest,
    )
    status = {"model": model, "runtime_exact": runtime.exact, "key": key.digest, **certification_status(key)}
    if json_output:
        click.echo(json.dumps(status, indent=2, sort_keys=True))
    else:
        color = "green" if status["status"] == CURRENT else "red"
        click.secho(f"  developer {model:<40} {status['status']}", fg=color)
        for field in status.get("changed", []):
            click.echo(f"      - changed since certification: {field}")
    if status["status"] != CURRENT:
        ctx.exit(1)


@main.group(name="evidence")
def evidence_group() -> None:
    """LR-R1-M1: the per-run attempt evidence store (local-only). Read-only,
    except ``prune``; built on the store's reader API."""


def _evidence_prelude(ctx: click.Context) -> None:
    """What main() did for every subcommand before the evidence group deferred it (the KUP path must not): report a configuration
    failure the historical way and configure logging, once per invocation."""
    config_error = ctx.obj.get("config_error")
    if config_error is not None:
        click.secho(f"Error loading configuration: {_user_error_text(config_error)}", fg="red", err=True)
        sys.exit(1)
    if not ctx.obj.get("evidence_logging_bootstrapped"):
        ctx.obj["evidence_logging_bootstrapped"] = True
        _bootstrap_logging(ctx.obj["config"])


def _evidence_state_dir(ctx: click.Context) -> str:
    from kriya.core.state_paths import resolve_state_directory

    _evidence_prelude(ctx)
    return resolve_state_directory(ctx.obj["config"])[0]


def _evidence_kup(ctx: click.Context, operation: str, request: Dict[str, Any], kup_version: int) -> None:
    """Print one KUP envelope for an evidence operation (exit 0; typed errors are envelopes). Never configures logging."""
    sys.dont_write_bytecode = True
    from kriya.kup.cli_ops import run_kup_operation
    from kriya.kup.inspect import encode_response, error_envelope
    from kriya.kup.policy import KUP_SCHEMA_VERSION, UNSUPPORTED_SCHEMA_VERSION

    if kup_version != KUP_SCHEMA_VERSION:
        click.echo(encode_response(error_envelope(operation, "cli", UNSUPPORTED_SCHEMA_VERSION,
                                                  f"KUP schema version {kup_version} is not supported (supported: {KUP_SCHEMA_VERSION})")))
        return
    config_error = ctx.obj.get("config_error")
    if config_error is not None:
        _traces_kup_config_error(config_error)
        return
    click.echo(encode_response(run_kup_operation(ctx.obj["config"], {"operation": operation, **request})))


_KUP_VERSION_OPTION = click.option("--kup-version", "kup_version", type=int, default=None,
                                   help="With --json: wrap the result in a KUP envelope of this schema version (1). Run Cockpit v1.1.")


def _answer_line(label: str, question: str, answer: Mapping[str, Any]) -> str:
    status = answer.get("status")
    if status == "RECORDED":
        return f"  {label} {question} RECORDED ({len(answer.get('items') or [])} record(s))"
    return f"  {label} {question} {str(status).replace('_', ' ')} ({answer.get('reason')})"


@evidence_group.command(name="show")
@click.argument("run_id", required=False)
@click.option("--content", "content_ref", help="Print the exact bytes of one content reference (sha256:...).")
@click.option("--json", "json_output", is_flag=True)
@click.pass_context
def evidence_show(ctx: click.Context, run_id: Optional[str], content_ref: Optional[str], json_output: bool) -> None:
    """List recorded runs, or show one run's identity, integrity and records."""
    from kriya.core.attempt_evidence import reader
    from kriya.core.attempt_evidence.explain import run_summary

    state_dir = _evidence_state_dir(ctx)
    if run_id is None:
        runs = reader.list_runs(state_dir)
        if json_output:
            click.echo(json.dumps({"state_dir": state_dir, "runs": runs}, indent=2))
        else:
            click.echo(f"Attempt evidence in {state_dir}: {len(runs)} run(s)")
            for name in runs:
                click.echo(f"  {name}")
        return
    if content_ref:
        try:
            data = reader.open_run(state_dir, run_id).blob(content_ref)
        except (reader.BlobCorrupt, OSError) as error:
            click.secho(f"content unavailable: {error}", fg="red", err=True)
            sys.exit(2)
        sys.stdout.buffer.write(data)
        return
    summary = run_summary(state_dir, run_id)
    if json_output:
        click.echo(json.dumps(summary, indent=2, sort_keys=True, default=str))
    elif summary["verification"] == reader.NOT_FOUND:
        click.echo(f"Run {run_id}: ATTEMPT EVIDENCE UNAVAILABLE (no store for this run)")
    else:
        click.echo(f"Run {run_id}: {summary['verification']}, {summary['records']} record(s), "
                   f"capture {summary.get('capture')}, sealed {summary['sealed']}")
        for kind, count in summary.get("kinds", {}).items():
            click.echo(f"  {kind}: {count}")
    if summary["verification"] == reader.NOT_FOUND:
        sys.exit(1)


@evidence_group.command(name="explain")
@click.argument("run_id")
@click.option("--json", "json_output", is_flag=True)
@click.pass_context
def evidence_explain(ctx: click.Context, run_id: str, json_output: bool) -> None:
    """Answer the nine attempt-evidence questions for each attempt of a run."""
    from kriya.core.attempt_evidence.explain import QUESTIONS, explain_run

    result = explain_run(_evidence_state_dir(ctx), run_id)
    if json_output:
        click.echo(json.dumps(result, indent=2, sort_keys=True, default=str))
    elif "unavailable" in result:
        click.echo(f"Run {run_id}: {result['unavailable']}")
    else:
        click.echo(f"Run {run_id}: evidence {result['verification']}, capture {result.get('capture')}")
        for attempt in result["attempts"]:
            click.echo(f"Attempt {attempt['attempt']} (unit {attempt['unit_id']}, "
                       f"invocation {attempt['invocation_seq']}):")
            for label, question in QUESTIONS.items():
                if label in attempt["answers"]:
                    click.echo(_answer_line(label, question, attempt["answers"][label]))
        if result["calls_outside_attempts"]:
            click.echo("Model calls outside attempts: " + ", ".join(
                f"{phase} {count}" for phase, count in result["calls_outside_attempts"].items()))
        click.echo("Run:")
        click.echo(_answer_line("Q9", QUESTIONS["Q9"], result["Q9"]))
    if "unavailable" in result:
        sys.exit(1)


@evidence_group.command(name="manifest")
@click.argument("run_id")
@click.option("--json", "json_output", is_flag=True)
@_KUP_VERSION_OPTION
@click.option("--snapshot-id", "snapshot_id", default=None,
              help="A published KUP snapshot: lets the manifest DERIVE why an absent store is absent (from the run's recorded event).")
@click.option("--from-trace", "from_trace", is_flag=True,
              help="RUN_ID is a TRACE row id (as history lists it): resolve the evidence run id from that row's recorded evidence.attempt_store event. Needs --snapshot-id.")
@click.pass_context
def evidence_manifest(ctx: click.Context, run_id: str, json_output: bool, kup_version: Optional[int], snapshot_id: Optional[str], from_trace: bool) -> None:
    """Read-only KUP: a run's attempt-evidence store metadata (capture mode, seal, gaps) or the derived reason it is absent."""
    if not json_output or kup_version is None:
        raise click.UsageError("evidence manifest is a KUP operation: pass --json --kup-version 1")
    _evidence_kup(ctx, "evidence.manifest", {"run_id": run_id, "snapshot_id": snapshot_id, "from_trace": from_trace}, kup_version)


@evidence_group.command(name="records")
@click.argument("run_id")
@click.option("--json", "json_output", is_flag=True)
@_KUP_VERSION_OPTION
@click.option("--unit", "unit", default=None, help="Only records of this unit id.")
@click.option("--phase", "phase", default=None, help="Only records whose stored phase equals this (verbatim).")
@click.option("--attempt", "attempt", type=int, default=None, help="Only records of this attempt number.")
@click.option("--role", "role", default=None, help="Only records of this model role.")
@click.option("--kind", "kinds", multiple=True, help="Only these record kinds (repeatable).")
@click.option("--from-seq", "from_seq", type=int, default=None, help="Only records with seq >= this.")
@click.option("-n", "--limit", "limit", type=int, default=None, help="Page size (default 200, maximum 1000).")
@click.option("--cursor", "cursor", default=None, help="The next_cursor of the previous page (bound to the run, the filters and the chain head).")
@click.pass_context
def evidence_records(ctx: click.Context, run_id: str, json_output: bool, kup_version: Optional[int], unit: Optional[str], phase: Optional[str],
                     attempt: Optional[int], role: Optional[str], kinds: tuple, from_seq: Optional[int], limit: Optional[int], cursor: Optional[str]) -> None:
    """Read-only KUP: one page of a verified store's records, verbatim, with reader-computed phase provenance."""
    if not json_output or kup_version is None:
        raise click.UsageError("evidence records is a KUP operation: pass --json --kup-version 1")
    _evidence_kup(ctx, "evidence.records", {"run_id": run_id, "unit": unit, "phase": phase, "attempt": attempt, "role": role,
                                            "kind": list(kinds) or None, "from_seq": from_seq, "limit": limit, "cursor": cursor}, kup_version)


@evidence_group.command(name="log")
@click.argument("run_id")
@click.option("--json", "json_output", is_flag=True)
@_KUP_VERSION_OPTION
@click.option("-n", "--limit", "limit", type=int, default=None, help="Page size (default 200, maximum 500).")
@click.option("--cursor", "cursor", default=None, help="The next_cursor of the previous page.")
@click.pass_context
def evidence_log(ctx: click.Context, run_id: str, json_output: bool, kup_version: Optional[int], limit: Optional[int], cursor: Optional[str]) -> None:
    """Read-only KUP: one bounded page of a run's real, redacted application log (<log dir>/runs/<run id>/kriya.log); the cockpit's Kriya Log."""
    if not json_output or kup_version is None:
        raise click.UsageError("evidence log is a KUP operation: pass --json --kup-version 1")
    _evidence_kup(ctx, "run.log", {"run_id": run_id, "limit": limit, "cursor": cursor}, kup_version)


@evidence_group.command(name="change-content")
@click.argument("run_id")
@click.option("--json", "json_output", is_flag=True)
@_KUP_VERSION_OPTION
@click.option("--seq", "seq", type=int, required=True, help="The seq of the candidate.change record.")
@click.option("--part", "part", required=True, help="Which kept part: diff, before, after, proposed or attempted_edits.")
@click.pass_context
def evidence_change_content(ctx: click.Context, run_id: str, json_output: bool, kup_version: Optional[int], seq: int, part: str) -> None:
    """Read-only KUP: ONE authorized, capped part of ONE recorded candidate change. Refused unless Kriya's own content_visibility is on."""
    if not json_output or kup_version is None:
        raise click.UsageError("evidence change-content is a KUP operation: pass --json --kup-version 1")
    _evidence_kup(ctx, "evidence.change_content", {"run_id": run_id, "seq": seq, "part": part}, kup_version)


@evidence_group.command(name="call-content")
@click.argument("run_id")
@click.option("--json", "json_output", is_flag=True)
@_KUP_VERSION_OPTION
@click.option("--seq", "seq", type=int, required=True, help="The seq of the model.request record.")
@click.option("--part", "part", required=True, help="Which kept part of the request: messages, tools or wire_body.")
@click.pass_context
def evidence_call_content(ctx: click.Context, run_id: str, json_output: bool, kup_version: Optional[int], seq: int, part: str) -> None:
    """Read-only KUP: ONE authorized, capped part of ONE recorded model request. Refused unless Kriya's own content_visibility is on."""
    if not json_output or kup_version is None:
        raise click.UsageError("evidence call-content is a KUP operation: pass --json --kup-version 1")
    _evidence_kup(ctx, "evidence.call_content", {"run_id": run_id, "seq": seq, "part": part}, kup_version)


@evidence_group.command(name="verify")
@click.argument("run_id")
@click.option("--json", "json_output", is_flag=True)
@_KUP_VERSION_OPTION
@click.pass_context
def evidence_verify(ctx: click.Context, run_id: str, json_output: bool, kup_version: Optional[int]) -> None:
    """Recompute a run's hash chain, blobs and seal (exit 0 only when VERIFIED; with --kup-version, always a KUP envelope and exit 0)."""
    from kriya.core.attempt_evidence import reader

    if kup_version is not None:
        if not json_output:
            raise click.UsageError("--kup-version requires --json")
        _evidence_kup(ctx, "evidence.verify", {"run_id": run_id}, kup_version)
        return
    try:
        verification = reader.open_run(_evidence_state_dir(ctx), run_id).verify()
    except (reader.UnsupportedEvidenceSchema, ValueError, OSError) as error:
        click.secho(f"evidence for {run_id} could not be read: {error}", fg="red", err=True)
        sys.exit(2)
    payload = {"run_id": run_id, "status": verification.status, "records": verification.record_count,
               "sealed": verification.sealed, "broken_seq": verification.broken_seq,
               "detail": verification.detail, "blob_problems": verification.blob_problems}
    if json_output:
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        click.echo(f"{run_id}: {verification.status} ({verification.record_count} record(s)"
                   + (f"; {verification.detail}" if verification.detail else "") + ")")
        for problem in verification.blob_problems:
            click.echo(f"  {problem}")
    if verification.status != reader.VERIFIED:
        sys.exit(1 if verification.status in (reader.UNSEALED, reader.NOT_FOUND) else 2)


@evidence_group.command(name="leak-check")
@click.argument("run_id")
@click.option("--hidden", "hidden", multiple=True, required=True, type=click.Path(exists=True, dir_okay=False),
              help="A file the model must never have seen (hidden test, oracle script); repeatable.")
@click.option("--public", "public", multiple=True, type=click.Path(exists=True, dir_okay=False),
              help="The public workspace counterpart(s) of the hidden files: lines they share are expected in prompts "
                   "and double as the positive control; repeatable.")
@click.option("--marker", "markers", multiple=True, help="Extra authority markers to grep for; the defaults always apply.")
@click.option("--json", "json_output", is_flag=True)
@click.pass_context
def evidence_leak_check(ctx: click.Context, run_id: str, hidden: tuple, public: tuple, markers: tuple, json_output: bool) -> None:
    """Prove, at blob level, that hidden oracle content never reached a model-facing request of a sealed run."""
    from kriya.core.attempt_evidence.leak_check import DEFAULT_MARKERS, LEAKED, check_run_files, summarize

    report = check_run_files(_evidence_state_dir(ctx), run_id, hidden=list(hidden), public=list(public),
                             markers=tuple(DEFAULT_MARKERS) + tuple(markers)).to_dict()
    if json_output:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        click.secho(summarize(report), fg="red" if report["verdict"] == LEAKED else "yellow" if report["hits"] or report["problems"] else "green")
        for hit in report["hits"]:
            click.echo(f"  HIT {hit['kind']} {hit['blob'][:19]}: {hit['what']}: {hit['unit']}")
        for problem in report["problems"]:
            click.echo(f"  {problem}")
    sys.exit(0 if report["verdict"] == "CLEAN" else 1)


@evidence_group.command(name="candidate")
@click.argument("run_id")
@click.option("--out", "out_dir", required=True, type=click.Path(file_okay=False),
              help="Directory to reconstruct the staged candidate into (must lie outside the workspace).")
@click.option("--attempt", type=int, default=None, help="Attempt number (default: the last staged attempt).")
@click.option("--json", "json_output", is_flag=True)
@click.pass_context
def evidence_candidate(ctx: click.Context, run_id: str, out_dir: str, attempt: Optional[int], json_output: bool) -> None:
    """Reconstruct a run's staged (possibly rejected) candidate from its sealed evidence for external judgement."""
    from kriya.core.attempt_evidence.candidate_export import export_candidate

    try:
        manifest = export_candidate(_evidence_state_dir(ctx), run_id, out_dir, attempt=attempt, workspace=os.getcwd())
    except (FileNotFoundError, ValueError) as error:
        click.secho(str(error), fg="red", err=True)
        sys.exit(2)
    if json_output:
        click.echo(json.dumps(manifest, indent=2, sort_keys=True))
    else:
        click.echo(f"Run {run_id} attempt {manifest.get('attempt')}: {len(manifest['paths'])} path(s) reconstructed under "
                   f"{out_dir}, {len(manifest['without_bytes'])} without bytes; store {manifest['store_verification']}")
        for entry in manifest["paths"]:
            click.echo(f"  {entry['path']} after {str(entry.get('after_digest'))[:12]}" + (" (deleted)" if entry["deleted"] else ""))
        if manifest.get("reason"):
            click.echo(f"  {manifest['reason']}")
    sys.exit(0 if manifest["paths"] else 1)


@evidence_group.command(name="prune")
@click.option("--dry-run", is_flag=True, help="Show what would be pruned; write nothing.")
@click.option("--workspace", type=click.Path(file_okay=False), default=".",
              help="Protect the runs this workspace references (default: the current directory).")
@click.option("--json", "json_output", is_flag=True)
@click.pass_context
def evidence_prune(ctx: click.Context, dry_run: bool, workspace: str, json_output: bool) -> None:
    """Apply evidence.attempt_recorder.retention to the store now."""
    from kriya.control.retention import workspace_run_references
    from kriya.core.attempt_evidence.retention import prune_evidence

    cfg: AppConfig = ctx.obj["config"]
    bounds = cfg.evidence.attempt_recorder.retention
    report = prune_evidence(_evidence_state_dir(ctx), keep_runs=bounds.keep_runs, max_bytes=bounds.max_bytes,
                            protect_run_ids=workspace_run_references(os.path.realpath(workspace)),
                            dry_run=dry_run)
    if json_output:
        click.echo(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return
    verb = "Would prune" if dry_run else "Pruned"
    click.echo(f"{verb} {len(report.pruned)} run store(s) ({report.freed_bytes} bytes); kept {len(report.kept)}, "
               f"protected {len(report.protected)}; {report.retained_bytes} bytes retained")
    for run_id in report.pruned:
        click.echo(f"  {run_id}")


main.add_command(metrics_group)


main.add_command(static_analysis_group)


@main.group(name="mcp")
def mcp_group() -> None:
    """TOOL-002 P2: inspect MCP tool identities and explicitly, durably
    approve or revoke invocation authority for them. Approval is never
    granted implicitly during `tools execute` (and `-y` never creates
    it) - it must be requested here, once, and it persists across
    processes until revoked or invalidated by drift."""
    pass


def _mcp_workspace_root() -> str:
    """The one workspace-identity source every TOOL-002 P2 command/resolver
    in this file derives from - identical to MCPManager.__init__'s own
    default-resolver construction (kriya/mcp/mcp.py) and to
    MCPManager.start_all()'s capability-profile resolution, so an approval
    granted here always binds to the exact workspace the real invocation-
    time resolver will check against."""
    return os.path.realpath(os.getcwd())


def _mcp_local_approval_path(workspace_root: str) -> str:
    """This workspace's local MCP invocation-approval store, resolved BEFORE
    any MCP server is started: a store configured inside the workspace
    (KRIYA_MCP_APPROVAL_HOME) is a typed operator error with its reason code
    and remediation, exit 1 - never a traceback and never a server spawn
    (MCP-APPROVAL-PATH-TRACEBACK-001, the AUTHORITY-INSPECT-TRACEBACK-001
    shape). The refusal itself is unchanged."""
    from kriya.mcp.invocation_approval import MCPTrustPathInsideWorkspaceError, default_local_approval_path
    try:
        return default_local_approval_path(workspace_root)
    except MCPTrustPathInsideWorkspaceError as error:
        _authority_fail(error)


def _mcp_load_store_or_refuse(path: str, action: str):
    """RDCG B-003(b) part 2: the local invocation-approval store as ``kriya mcp approve|revoke`` must see it - None only when it was never written. A store that exists but cannot be read
    (corrupt, not UTF-8, an unknown schema, an unreadable file) is a typed operator refusal (exit 1, the canonical APPROVAL_STORE_UNREADABLE_OR_INVALID code): it is never treated as absent,
    never overwritten and never merged into, so no earlier approval evidence is discarded and no approval is written over uncertain authority state. Kriya offers no automatic repair here:
    the person inspects the file and moves it aside themself."""
    from kriya.mcp.invocation_approval import REASON_STORE_UNREADABLE, MCPApprovalArtifactError, load_approval_artifact
    try:
        return load_approval_artifact(path)
    except MCPApprovalArtifactError as error:  # the loader types every read failure (open errors included) as this; a survivor mutant proved an OSError branch here unreachable
        click.secho(
            f"Cannot {action}: [{REASON_STORE_UNREADABLE}] the local invocation-approval store at {path} exists but cannot be read ({error}). It was left untouched and no approval "
            "was changed; inspect it, then move it aside yourself if it is not evidence you need.", fg="red", err=True,
        )
        sys.exit(1)


async def _discover_mcp_tools(cfg: AppConfig):
    """Starts a real Kernel - spawning every configured MCP server exactly
    like `tools list`/`tools execute` do - and returns (kernel, pairs)
    where pairs are the LIVE (flattened_name, MCPTool) entries currently
    held by the kernel's own tool registry. This is the ONLY way any `mcp`
    subcommand resolves an operator-supplied name to a structured
    identity: by looking up the SAME registry entry `tools execute` itself
    would dispatch to, never by parsing/splitting the flattened name
    string (Invariant 14) - so even under a flattened-name collision
    between two servers, whichever MCPTool object the registry actually
    holds under that name is exactly the one approval binds to, matching
    whichever object real execution would actually invoke."""
    from kriya.mcp.mcp import MCPTool

    kernel = Kernel(config=cfg)
    await kernel.start()
    pairs = []
    for name in kernel.registry.list_components("tool"):
        tool = kernel.registry.get("tool", name)
        if isinstance(tool, MCPTool):
            pairs.append((name, tool))
    return kernel, pairs


def _print_mcp_identity(flattened_name: str, tool: Any, approved: bool) -> None:
    """TASK 5 - authority information sufficient for a meaningful approval
    decision, with the server's own untrusted description clearly
    separated (labeled) from authority facts rather than presented as one
    of them."""
    profile = tool.client.capability_profile
    click.secho(f"\n  - {flattened_name}", bold=True, fg="cyan")
    click.echo(f"      server identity:       {tool.identity.server_identity}")
    click.echo(f"      tool name:             {tool.identity.tool_name}")
    click.echo(f"      schema digest:         {tool.identity.schema_digest[:16]}...")
    click.echo(
        f"      capability profile:    {tool.capability_profile_identity.profile_digest[:16]}... "
        f"(workspace_read={profile.workspace_read}, workspace_write={profile.workspace_write}, "
        f"network={profile.network.value})"
    )
    click.echo(f"      containment required:  {tool.client.containment_required}")
    click.echo(
        f"      containment active:    {tool.client.containment_active} "
        f"(backend={tool.client.containment_backend_name})"
    )
    click.echo(f"      description (untrusted, informational only): {tool.description!r}")
    status = click.style("APPROVED (current)", fg="green") if approved else click.style("NOT APPROVED", fg="yellow")
    click.echo(f"      invocation approval:   {status}")


@mcp_group.command(name="inspect")
@click.pass_context
def mcp_inspect(ctx: click.Context) -> None:
    """Discover every configured MCP server's tools and show their exact
    identity, TOOL-003 capability profile, containment state, and current
    invocation-approval status. Read-only - starts configured MCP servers
    to discover their real schema/identity but never writes an approval."""
    cfg: AppConfig = ctx.obj['config']
    if not cfg.mcp:
        click.echo("No MCP servers configured.")
        return

    from kriya.context.workspace_identity import workspace_identity
    from kriya.mcp.invocation_approval import (
        is_tool_approved,
        load_approval_artifact,
    )

    workspace_root = _mcp_workspace_root()
    store_path = _mcp_local_approval_path(workspace_root)

    async def run() -> None:
        kernel, pairs = await _discover_mcp_tools(cfg)
        try:
            if not pairs:
                click.echo("No MCP tools discovered.")
                return
            path = store_path
            try:
                artifact = load_approval_artifact(path)
            except Exception as e:
                click.secho(
                    f"Warning: local invocation-approval store at {path} is present but "
                    f"invalid ({e}) - treating as no approvals (fail closed).", fg="yellow",
                )
                artifact = None
            click.secho(f"=== MCP tools ({len(pairs)}) ===", bold=True)
            for flattened_name, tool in pairs:
                approved = artifact is not None and is_tool_approved(
                    artifact, workspace_identity(workspace_root),
                    tool.identity, tool.capability_profile_identity.profile_digest,
                )
                _print_mcp_identity(flattened_name, tool, approved)
        finally:
            await kernel.stop()

    try:
        asyncio.run(run())
    except Exception as e:
        click.secho(f"Error: {e}", fg="red")
        sys.exit(1)


@mcp_group.command(name="approve")
@click.argument('tool_name')
@click.option('--confirm', is_flag=True, default=False,
              help="Skip the interactive confirmation prompt.")
@click.pass_context
def mcp_approve(ctx: click.Context, tool_name: str, confirm: bool) -> None:
    """Explicitly, durably approve invocation of TOOL_NAME - the exact
    flattened name shown by `kriya mcp inspect` / `kriya tools list`
    (e.g. `myserver_mytool`).

    Always re-discovers TOOL_NAME fresh from a real, currently-running MCP
    connection - never reuses a prior `inspect` call's output - and binds
    the approval to its EXACT (workspace, server identity, tool name,
    schema digest, capability-profile digest) at the moment of approval,
    closing the TOCTOU window by construction."""
    cfg: AppConfig = ctx.obj['config']
    if not cfg.mcp:
        click.secho("No MCP servers configured - nothing to approve.", fg="yellow")
        return

    from kriya.context.workspace_identity import workspace_identity
    from kriya.mcp.invocation_approval import (
        add_approval,
        empty_artifact,
        save_approval_artifact,
    )

    workspace_root = _mcp_workspace_root()
    store_path = _mcp_local_approval_path(workspace_root)
    _mcp_load_store_or_refuse(store_path, "approve")  # refused before any MCP server is started

    async def run() -> None:
        kernel, pairs = await _discover_mcp_tools(cfg)
        try:
            match = next((tool for name, tool in pairs if name == tool_name), None)
            if match is None:
                click.secho(
                    f"MCP tool '{tool_name}' was not discovered among currently configured/"
                    "reachable servers - run 'kriya mcp inspect' to see exact available names.",
                    fg="red",
                )
                sys.exit(1)

            _print_mcp_identity(tool_name, match, approved=False)

            if not confirm:
                if not sys.stdin.isatty():
                    click.secho(
                        "\nError: Non-TTY (piped) input detected. You must pass --confirm to "
                        "approve non-interactively.", fg="red",
                    )
                    sys.exit(1)
                if not click.confirm(
                    "\nGrant explicit, durable invocation approval to exactly this tool "
                    "identity/capability binding shown above?"
                ):
                    click.echo("Not approved - no artifact written.")
                    sys.exit(1)

            path = store_path
            existing = _mcp_load_store_or_refuse(path, "approve")  # again at the write: a store that became unreadable since the check is still never overwritten
            base = existing if existing is not None else empty_artifact(workspace_identity(workspace_root))
            updated = add_approval(base, match.identity, match.capability_profile_identity.profile_digest)
            save_approval_artifact(path, updated)
            click.secho(f"\nApproved. Durable invocation approval written to {path}.", fg="green", bold=True)
        finally:
            await kernel.stop()

    try:
        asyncio.run(run())
    except SystemExit:
        raise
    except Exception as e:
        click.secho(f"Error: {e}", fg="red")
        sys.exit(1)


@mcp_group.command(name="revoke")
@click.argument('tool_name')
@click.pass_context
def mcp_revoke(ctx: click.Context, tool_name: str) -> None:
    """Immediately revoke any durable invocation approval for TOOL_NAME
    (matches on exact server identity + tool name, even if its schema or
    capability profile has since drifted from what was originally
    approved - an operator must be able to revoke a stale approval too).
    Idempotent, and takes effect on the very next invocation - no restart
    of Kriya required."""
    cfg: AppConfig = ctx.obj['config']
    if not cfg.mcp:
        click.secho("No MCP servers configured - nothing to revoke.", fg="yellow")
        return

    from kriya.mcp.invocation_approval import (
        remove_approvals_for_identity,
        save_approval_artifact,
    )

    workspace_root = _mcp_workspace_root()
    store_path = _mcp_local_approval_path(workspace_root)
    _mcp_load_store_or_refuse(store_path, "revoke")  # refused before any MCP server is started

    async def run() -> None:
        kernel, pairs = await _discover_mcp_tools(cfg)
        try:
            match = next((tool for name, tool in pairs if name == tool_name), None)
            if match is None:
                click.secho(
                    f"MCP tool '{tool_name}' was not discovered among currently configured/"
                    "reachable servers - run 'kriya mcp inspect' to see exact available names.",
                    fg="red",
                )
                sys.exit(1)

            path = store_path
            artifact = _mcp_load_store_or_refuse(path, "revoke")  # an unreadable store is not "nothing to revoke": it may hold the approval being revoked
            if artifact is None:
                click.echo(f"No local invocation-approval store at {path} - nothing to revoke.")
                return

            updated, removed = remove_approvals_for_identity(artifact, match.identity)
            save_approval_artifact(path, updated)
            if removed:
                click.secho(f"Revoked {removed} approval record(s) for '{tool_name}'.", fg="yellow", bold=True)
            else:
                click.echo(f"No existing approval on file for '{tool_name}' - nothing to revoke.")
        finally:
            await kernel.stop()

    try:
        asyncio.run(run())
    except SystemExit:
        raise
    except Exception as e:
        click.secho(f"Error: {e}", fg="red")
        sys.exit(1)


@main.command()
@click.argument('path', type=click.Path(exists=True))
@click.option('--changed', '-d', is_flag=True, default=False, help="Only index files changed in git.")
@click.option('--force', '-f', is_flag=True, default=False, help="Force complete re-indexing.")
@click.pass_context
def analyze(ctx: click.Context, path: str, changed: bool, force: bool) -> None:
    """Analyze and index a repository directory."""
    cfg: AppConfig = ctx.obj['config']
    # click.Path(exists=True) accepts a file too, but analyze() walks path as a
    # directory (os.walk on a file path silently yields nothing) - confirmed
    # live: pointing analyze at a single file produced an empty-looking but
    # "successful" analysis (languages: {}, total_files_indexed: 0) with no
    # error or indication that a directory was actually required, despite the
    # command's own docstring saying exactly that.
    if not os.path.isdir(path):
        click.secho(f"Error: '{path}' is a file, not a directory - analyze requires a repository directory.", fg="red", err=True)
        sys.exit(1)
    analyzer = RepositoryAnalyzer(path)
    try:
        model = analyzer.analyze()
        # The JSON payload is the only thing that belongs on stdout - everything
        # from here down is progress/status narration and goes to stderr
        # (err=True / file=sys.stderr), so `kriya analyze . | jq .` (or any
        # other downstream JSON consumer) doesn't choke on trailing chrome
        # printed after the closing brace. Confirmed live before this fix: the
        # index-building messages and progress bar were plain stdout output,
        # appended right after the JSON on the same stream.
        click.echo(model.model_dump_json(indent=2))

        if os.path.isdir(path):
            click.secho("\nBuilding semantic repository index...", bold=True, fg="cyan", err=True)

            progress_bar = None

            def progress_callback(filepath: str, idx: int, total: int):
                nonlocal progress_bar
                if progress_bar is None:
                    progress_bar = click.progressbar(length=total, label="Indexing repository files", file=sys.stderr)

                # Check if it is a skip or compile
                if "[Up-to-date]" in filepath:
                    label_text = f"Skipping: {filepath[:30]}"
                else:
                    label_text = f"Indexing: {filepath[:30]}"

                progress_bar.label = label_text.ljust(45)
                progress_bar.update(1)

            async def run_indexing():
                return await analyzer.index_repository(cfg, changed=changed, force=force,
                                                       progress_callback=progress_callback)

            report = asyncio.run(run_indexing())
            if progress_bar:
                progress_bar.render_finish()
            if report is not None and report.failed:
                # EMBEDDING-CONTRACT-001: a file without current vectors is
                # never reported as indexed.
                reasons: Dict[str, int] = {}
                for reason in report.failed.values():
                    reasons[reason] = reasons.get(reason, 0) + 1
                click.secho(
                    f"Indexing incomplete: {report.indexed} file(s) indexed, {len(report.failed)} failed "
                    f"({', '.join(f'{r}={n}' for r, n in sorted(reasons.items()))}). Failed files have no "
                    "current vectors and will be retried on the next run.", fg="red", err=True,
                )
                sys.exit(1)
            if report is not None and report.embedding_rebuilt_from:
                click.secho(f"The index was built under another embedding identity "
                            f"({report.embedding_rebuilt_from[:12]}); it was rebuilt under the served one "
                            f"({report.fingerprint[:12]}).", fg="yellow", err=True)
            if report is not None and report.structure_rebuilt:
                click.secho("The structural index was built by another parser identity; it was rebuilt.",
                            fg="yellow", err=True)
            click.secho("Success: Semantic index compiled and cached to disk.", fg="green", err=True)
    except Exception as e:
        click.secho(f"Analysis failed: {e}", fg="red", err=True)
        sys.exit(1)

@main.group(name="skills")
def skills_group() -> None:
    """Manage platform engineering skills."""
    pass

@skills_group.command(name="list")
@click.pass_context
def skills_list(ctx: click.Context) -> None:
    """List all registered skills and staged/active conventions."""
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()
    se = SkillEngine.from_config(cfg)
    se.discover_and_load()
    
    skills = se.list_skills()
    if not skills:
        click.echo("No skills discovered. You can create one with 'kriya skills create <name>'.")
        return
        
    click.secho(f"=== Discovered Skills ({len(skills)}) ===", bold=True)
    for s in skills:
        if s.verified:
            provenance = []
            if s.verified_context:
                provenance.append(s.verified_context)
            if s.verified_at:
                provenance.append(f"on {s.verified_at}")
            verified_str = " [VERIFIED" + (f" - {', '.join(provenance)}" if provenance else "") + "]"
            verified_fg = "green"
        else:
            verified_str = " [UNVERIFIED]"
            verified_fg = "yellow"
        click.echo(f"  - {s.name}: {s.description} [Category: {s.category}]", nl=False)
        click.secho(verified_str, fg=verified_fg)
        staged_file = os.path.join(cfg.paths.skills, s.name.lower(), "staged_rules.txt")
        if not os.path.exists(staged_file):
            staged_file = os.path.join(cfg.paths.skills, s.name, "staged_rules.txt")
        if os.path.exists(staged_file):
            try:
                with open(staged_file, "r", encoding="utf-8") as sf:
                    lines = [line.strip() for line in sf if line.strip()]
                if lines:
                    click.secho(f"    [STAGED RULES PENDING REVIEW ({len(lines)})]:", fg="yellow")
                    for line in lines:
                        # A "[CONFLICT]" line is a flagged contradiction, not a plain
                        # staged rule - 'skills approve' won't auto-promote it (needs a
                        # manual decision), so call it out distinctly here too.
                        if line.startswith("[CONFLICT]"):
                            click.secho(f"      * {line}", fg="red")
                        else:
                            click.echo(f"      * {line}")
            except Exception as e:
                logger.debug(f"Failed to read staged rules file '{staged_file}': {e}")

@skills_group.command(name="show")
@click.argument('skill_name')
@click.pass_context
def skills_show(ctx: click.Context, skill_name: str) -> None:
    """Display information about a specific skill."""
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()
    se = SkillEngine.from_config(cfg)
    se.discover_and_load()
    
    try:
        s = se.get_skill(skill_name)
        click.secho(f"=== Skill: {s.name} ===", bold=True, fg="cyan")
        click.echo(f"Description: {s.description}")
        click.echo(f"Category:    {s.category}")
        click.echo(f"Tags:        {', '.join(s.tags)}")
        if s.verified:
            click.secho(f"Verified:    yes (context: {s.verified_context or 'unspecified'}, on {s.verified_at or 'unknown date'})", fg="green")
            click.echo("             Run 'kriya skills unverify " + skill_name + "' if you believe this is now stale.")
        else:
            click.secho("Verified:    no - future generation runs will be asked to strengthen this skill.", fg="yellow")
            if s.verified_claim:
                click.echo("             (its skill.yaml says verified: true, but a skill inside the workspace cannot attest its own verification)")


        if s.rules:
            click.secho("\nRules:", bold=True)
            unverified_texts = set()
            if s.source_path:
                from kriya.skills.skill import load_rule_provenance
                unverified_texts = {
                    p["text"] for p in load_rule_provenance(s.source_path) if not p.get("verified", False)
                }
            for r in s.rules:
                if r in unverified_texts:
                    click.secho(f"  - {r} ", fg="yellow", nl=False)
                    click.secho("[unverified]", fg="yellow", dim=True)
                else:
                    click.echo(f"  - {r}")

        if s.instructions:
            click.secho("\nInstructions:", bold=True)
            click.echo(s.instructions)
            
        if s.examples:
            click.secho("\nExamples:", bold=True)
            for name, content in s.examples.items():
                click.secho(f"  [{name}]", bold=True, fg="yellow")
                click.echo(content)
    except KeyError:
        click.secho(f"Skill '{skill_name}' not found.", fg="red")
        sys.exit(1)

@skills_group.command(name="readiness")
@click.argument('skill_name')
@click.pass_context
def skills_readiness(ctx: click.Context, skill_name: str) -> None:
    """Score a skill's knowledge against the 10-category readiness rubric (0-4 per
    category, scoring both staged and already-approved structured facts together)."""
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()
    se = SkillEngine.from_config(cfg)
    se.discover_and_load()

    try:
        s = se.get_skill(skill_name)
    except KeyError:
        click.secho(f"Skill '{skill_name}' not found.", fg="red")
        sys.exit(1)
        return

    from kriya.knowledge import staging
    from kriya.knowledge.rubric import score_skill

    facts = staging.load_staged(s.source_path) + staging.load_knowledge(s.source_path)
    readiness = score_skill(s.name, facts)

    click.secho(f"=== Readiness: {s.name} ===", bold=True, fg="cyan")
    click.echo(f"Overall level: {readiness.overall_level}/4 (a skill is only as ready as its weakest category)")
    for category, level in readiness.category_levels.items():
        fg = "green" if level >= 3 else ("yellow" if level > 0 else "red")
        click.secho(f"  {category:<15} Level {level}/4", fg=fg)
    if readiness.missing_categories:
        click.secho(f"\nMissing entirely: {', '.join(readiness.missing_categories)}", fg="red")
    click.echo("\nRun 'kriya skills gaps " + skill_name + "' for targeted questions on what's still thin.")

@skills_group.command(name="gaps")
@click.argument('skill_name')
@click.option('--interactive', is_flag=True, help="Prompt for an answer to each gap question and record it immediately.")
@click.pass_context
def skills_gaps(ctx: click.Context, skill_name: str, interactive: bool) -> None:
    """Show targeted questions for whatever the readiness rubric says is still thin,
    instead of a blank rules.txt - optionally answer them right here with --interactive."""
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()
    se = SkillEngine.from_config(cfg, operator=True)
    se.discover_and_load()

    try:
        s = se.get_skill(skill_name)
    except KeyError:
        click.secho(f"Skill '{skill_name}' not found.", fg="red")
        sys.exit(1)
        return

    from kriya.knowledge import scaffold, staging
    from kriya.knowledge.rubric import score_skill

    facts = staging.load_staged(s.source_path) + staging.load_knowledge(s.source_path)
    readiness = score_skill(s.name, facts)
    questions = scaffold.generate_gap_questions(readiness)

    if not questions:
        click.secho(f"'{s.name}' already clears the readiness threshold in every category.", fg="green")
        return

    click.secho(f"=== Knowledge gaps: {s.name} ===", bold=True, fg="cyan")
    for i, question in enumerate(questions, 1):
        click.echo(f"  {i}. {question}")
        if interactive:
            category = question.split(":", 1)[0].lstrip("[")
            answer = click.prompt("     Answer (blank to skip)", default="", show_default=False)
            if answer.strip():
                written = scaffold.record_scaffold_answer(s.source_path, category, answer.strip(), engine=se)
                if written:
                    click.secho("     Recorded.", fg="green")
                else:
                    click.secho("     Skipped - duplicates an existing rule.", fg="yellow")

@skills_group.command(name="create")
@click.argument('skill_name')
@click.pass_context
def skills_create(ctx: click.Context, skill_name: str) -> None:
    """Create a default skeleton for a new skill."""
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()

    from kriya.skills.skill import is_accidental_shared_skills_write
    if is_accidental_shared_skills_write(cfg.paths.skills, os.getcwd()):
        click.secho(
            f"Warning: this project's config doesn't set paths.skills, so '{skill_name}' is about "
            f"to be created in Kriya's own SHARED install skills directory "
            f"({os.path.abspath(cfg.paths.skills)}) instead of a project-local one - every other "
            f"project using Kriya would inherit it. If that's not intended, stop now (Ctrl+C) and "
            f"set paths.skills in this project's kriya.yaml, e.g. \"./skills\".",
            fg="red", bold=True,
        )

    os.makedirs(cfg.paths.skills, exist_ok=True)

    se = SkillEngine.from_config(cfg, operator=True)
    try:
        path = se.create_skill_skeleton(skill_name)
        click.secho(f"Successfully created skill skeleton at: {path}", fg="green")
    except Exception as e:
        click.secho(f"Failed to create skill: {e}", fg="red")
        sys.exit(1)

@skills_group.command(name="approve")
@click.argument('skill_name')
@click.pass_context
def skills_approve(ctx: click.Context, skill_name: str) -> None:
    """Approve all staged rules/knowledge facts for a specific skill, promoting them
    to rules.txt (and, for structured facts, knowledge.json)."""
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()
    skill_folder = os.path.join(cfg.paths.skills, skill_name.lower())
    if not os.path.exists(skill_folder):
        skill_folder = os.path.join(cfg.paths.skills, skill_name)
    staged_file = os.path.join(skill_folder, "staged_rules.txt")
    rules_file = os.path.join(skill_folder, "rules.txt")
    se = SkillEngine.from_config(cfg, operator=True)      # C-04: the operator's writes go through the Skills owner's one entry too

    approved_anything = False

    if os.path.exists(staged_file):
        try:
            with open(staged_file, "r", encoding="utf-8") as sf:
                staged_lines = [line.strip() for line in sf if line.strip()]

            # A "[CONFLICT] ..." line (written by _stage_skill_conflicts, the only
            # writer of this file today) records a genuine contradiction between a
            # candidate rule and one already in rules.txt - it needs a human to pick
            # a side, not a blind append. Promoting it as-is would write the raw
            # diagnostic sentence (marker, losing candidate, contradicted rule, and
            # the model's reasoning all together) into rules.txt as if it were a
            # trusted engineering rule, feeding straight into every future
            # generation prompt - defeating the entire reason this staging exists
            # (2026-08-15 SME review, stage 5, Finding 1). Only plain staged rules
            # get auto-promoted; conflicts stay staged for manual resolution.
            promotable = [line for line in staged_lines if not line.startswith("[CONFLICT]")]
            unresolved_conflicts = [line for line in staged_lines if line.startswith("[CONFLICT]")]

            if promotable:
                se.write_skill_path(rules_file, SkillEngine.existing_text(rules_file) + "".join(f"\n{line}" for line in promotable))
                approved_anything = True
                click.secho(f"Approved and promoted {len(promotable)} rule(s) to rules.txt for skill '{skill_name}'.", fg="green")

            if unresolved_conflicts:
                se.write_skill_path(staged_file, "".join(f"{line}\n" for line in unresolved_conflicts))
                click.secho(
                    f"{len(unresolved_conflicts)} flagged conflict(s) for skill '{skill_name}' were NOT "
                    "auto-promoted - each needs a manual decision. Review them and edit rules.txt/"
                    "staged_rules.txt directly to resolve.",
                    fg="yellow",
                )
            else:
                se.write_skill_path(staged_file, None)
        except Exception as e:
            click.secho(f"Failed to approve staged rules: {e}", fg="red")

    from kriya.knowledge import staging
    staged_facts = staging.load_staged(skill_folder)
    if staged_facts:
        try:
            promoted = staging.promote_staged(skill_folder, engine=se)
            approved_anything = True
            click.secho(f"Approved and promoted {len(promoted)} structured knowledge fact(s) for skill '{skill_name}'.", fg="green")
        except Exception as e:
            click.secho(f"Failed to approve staged knowledge facts: {e}", fg="red")

    if not approved_anything:
        click.secho(f"No staged rules or knowledge facts found for skill '{skill_name}'.", fg="yellow")

@skills_group.command(name="promote")
@click.argument('source_skill')
@click.argument('target_skill')
@click.option('--rule', help="Promote exactly this one rule (must already be an approved rule in the source skill's rules.txt).")
@click.option('--all', 'promote_all', is_flag=True, help="Promote every approved rule in the source skill not already present in the target.")
@click.pass_context
def skills_promote(ctx: click.Context, source_skill: str, target_skill: str, rule: Optional[str], promote_all: bool) -> None:
    """Promote a validated, repo-local lesson into a shared, reusable skill.

    Lesson extraction (kriya generate's auto-debugging loop) and 'kriya skills approve'
    only ever affect a single repo's private auto-<repo-slug> skill - the same mistake
    has to be independently rediscovered in every other project that uses the same
    technology. This promotes an already-approved rule from SOURCE_SKILL up into
    TARGET_SKILL in Kriya's shared skill library, so every future project benefits.

    Deliberately requires interactive confirmation with no --yes bypass, even under
    'generate -y' - promoting into a shared skill affects every future project that
    uses it, not just the current one, and should never happen unattended.
    """
    if not rule and not promote_all:
        click.secho("Specify either --rule \"<exact text>\" or --all.", fg="red")
        sys.exit(1)
    if rule and promote_all:
        click.secho("Specify only one of --rule or --all, not both.", fg="red")
        sys.exit(1)

    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()

    # Source: the project-local skills dir (cfg.paths.skills), typically where an
    # auto-<repo-slug> skill's already-human-approved rules.txt lives.
    source_folder = os.path.join(cfg.paths.skills, source_skill.lower())
    if not os.path.exists(source_folder):
        source_folder = os.path.join(cfg.paths.skills, source_skill)
    source_rules_file = os.path.join(source_folder, "rules.txt")
    if not os.path.exists(source_rules_file):
        click.secho(f"No approved rules.txt found for source skill '{source_skill}' at {source_rules_file}.", fg="red")
        sys.exit(1)

    with open(source_rules_file, "r", encoding="utf-8") as sf:
        source_rules = [line.strip() for line in sf if line.strip()]
    if not source_rules:
        click.secho(f"Source skill '{source_skill}' has no approved rules to promote.", fg="yellow")
        return

    # Target: always Kriya's own shared, global skill library - not whatever
    # project-local skills dir happens to be active for this invocation - promotion
    # is meant to benefit every future project, not just the current one.
    global_skills_dir = _get_global_skills_dir()
    target_folder = os.path.join(global_skills_dir, target_skill.lower())
    if not os.path.exists(target_folder):
        target_folder = os.path.join(global_skills_dir, target_skill)
    if not os.path.exists(target_folder):
        click.secho(
            f"Target skill '{target_skill}' does not exist in the shared skill library at {global_skills_dir}. "
            f"Use 'kriya skills create {target_skill}' first if this should be a new shared skill.",
            fg="red"
        )
        sys.exit(1)
    target_rules_file = os.path.join(target_folder, "rules.txt")

    existing_target_rules = []
    if os.path.exists(target_rules_file):
        with open(target_rules_file, "r", encoding="utf-8") as tf:
            existing_target_rules = [line.strip() for line in tf if line.strip()]

    if rule:
        if rule not in source_rules:
            click.secho(f"Rule not found in '{source_skill}'s approved rules.txt: {rule}", fg="red")
            sys.exit(1)
        candidates = [rule]
    else:
        candidates = source_rules

    to_promote = [r for r in candidates if r not in existing_target_rules]
    if not to_promote:
        click.secho("Nothing to promote - the specified rule(s) are already present in the target skill.", fg="yellow")
        return

    click.secho(f"\nAbout to promote {len(to_promote)} rule(s) from '{source_skill}' into the SHARED skill '{target_skill}':", bold=True, fg="yellow")
    click.echo(f"  Target: {target_rules_file}")
    for r in to_promote:
        click.echo(f"  + {r}")
    click.secho("\nThis affects every future project that uses this skill, not just the current one.", fg="yellow")
    if not click.confirm("Proceed?"):
        click.secho("Aborted.", fg="red")
        return

    # C-04: the one operator command that writes the shipped library, through the Skills owner's one entry (an engine the person points
    # at the library itself). In a source checkout the commit below makes the promoted rule part of the product's tracked content.
    target_engine = SkillEngine(global_skills_dir, load_global=False, operator=True)
    target_engine.write_skill_path(target_rules_file, SkillEngine.existing_text(target_rules_file) + "".join(f"\n{r}" for r in to_promote))
    target_engine.commit_skill_change(target_rules_file, f"Kriya: promote {len(to_promote)} rule(s) from '{source_skill}' into skill '{target_skill}'")

    # A human explicitly vouching for a rule is at least as strong a trust signal as an
    # automated passing Runtime Verification run - mark the target skill verified too,
    # so future generations stop being asked to strengthen it.
    target_engine.discover_and_load()
    target_engine.mark_verified(target_skill, context=f"promoted from '{source_skill}'")

    click.secho(f"Successfully promoted {len(to_promote)} rule(s) into shared skill '{target_skill}'.", fg="green")

@skills_group.command(name="unverify")
@click.argument('skill_name')
@click.pass_context
def skills_unverify(ctx: click.Context, skill_name: str) -> None:
    """Resets a skill's verified status, so future generation runs are asked to
    strengthen/re-confirm it again.

    Deliberately manual - a failing Runtime Verification run never automatically
    demotes a previously-verified skill, since attributing a failure to one specific
    skill among several active ones is unreliable. Use this when you know a skill has
    gone stale for any reason (a pinned version got yanked, a new major version
    changed the config shape, an approach became deprecated) - check 'kriya skills
    show <name>' first to see when/what it was last verified for.
    """
    cfg: AppConfig = ctx.parent.obj['config'] if ctx.parent else load_config()
    se = SkillEngine.from_config(cfg, operator=True)
    se.discover_and_load()

    try:
        skill = se.get_skill(skill_name)
    except KeyError:
        click.secho(f"Skill '{skill_name}' not found.", fg="red")
        sys.exit(1)

    if not (skill.verified or skill.verified_claim) and not skill.verification_gap_acknowledged:
        click.secho(f"Skill '{skill_name}' is already unverified.", fg="yellow")
        return

    if se.mark_unverified(skill_name):
        click.secho(f"Skill '{skill_name}' reset to unverified - future generation runs will be asked to strengthen it again.", fg="green")
    else:
        click.secho(f"Failed to update skill '{skill_name}'.", fg="red")
        sys.exit(1)

def _print_static_analysis_banner(res: Dict[str, Any]) -> None:
    """PRD-031A: any static-analysis outcome other than a clean PASS is
    printed unmissably; ACCEPTED_RISK is never presented as a pass."""
    summary = res.get("static_analysis")
    if not summary or summary.get("outcome") == "PASS":
        return
    color = "red" if summary.get("outcome") in ("ACCEPTED_RISK", "BLOCKED", "UNKNOWN") else "yellow"
    click.secho(f"\n{summary.get('banner')}", fg=color, bold=True)
    if summary.get("evidence_path"):
        click.echo(f"Static-analysis evidence: {summary['evidence_path']}")


def _print_workspace_commit_failure(res: Dict[str, Any]) -> None:
    """PRD-032: the verified candidate's terminal commit did not commit -
    neither a toolchain problem nor a retryable code defect. W3-6: read from the
    recorded ``workspace_commit_failure`` (the authoritative terminal state, which
    both the direct and the enforce result carry), not from the derived
    ``failure_category`` label."""
    failure = res.get("workspace_commit_failure")
    if not failure:
        return
    advice = (
        "The workspace state is UNCERTAIN: run `kriya runs recover` before any other run."
        if failure.get("workspace_state") == "UNCERTAIN"
        else "The workspace is unchanged. Resolve the reason above (a concurrent edit, a candidate "
             "changed after verification, a disk or permission problem, refused static-analysis "
             "evidence) and run again."
    )
    click.secho(f"\n[WORKSPACE COMMIT NOT COMPLETED] {res.get('environment_failure') or failure.get('error')}\n{advice}",
                fg="yellow", bold=True)


async def _dispatch_generation(we: "WorkflowEngine", cfg: AppConfig, **kwargs: Any) -> Dict[str, Any]:
    """MA7.1 - routes through WorkflowController when workflow_controller.enabled
    (kriya.yaml, default False) so its shadow-mode control-plane bookkeeping
    (MA5/MA6) actually runs alongside a real `kriya generate` call instead
    of being permanently unreachable, per WorkflowController's own
    docstring. `mode` is "legacy", "shadow" or (since MA7.8) "enforce"; with
    the packaged default (enabled=False) this is a pure passthrough to
    we.run_generation_workflow, which runs the goal as a one-unit
    ExecutionPlan (PRD-008A). Module-level (not a nested closure inside
    `generate()`) so it's independently unit-testable without invoking the
    full CLI command."""
    if cfg.workflow_controller.enabled or "mr_mode" in kwargs or "mr_set_digest" in kwargs:
        # MR-2: an MR run always goes through the controller, which refuses it typed (MR_MODE_REQUIRES_ENFORCE) off the enforce path.
        result = await WorkflowController(we).execute(
            migration_mode=cfg.workflow_controller.mode if cfg.workflow_controller.enabled else "legacy", **kwargs,
        )
        return result.legacy_result
    return await we.run_generation_workflow(**kwargs)


async def _learned_reference_context(cfg: AppConfig, query: str) -> str:
    """Learned knowledge (``kriya learn``) relevant to ``query`` - the user's
    own words - with provenance, for the model's context only: the caller
    passes it as ``reference_context``, which is fenced as untrusted and never
    joined to the goal (AUTH-GOAL-CONTAMINATION-001, KNOWLEDGE-READPATH-001).
    Anything that kept it from being used is shown on stderr."""
    from kriya.memory.learned_knowledge import retrieve_learned_references

    retrieval = await retrieve_learned_references(cfg, query)
    for note in retrieval.warnings():
        click.secho(note, fg="yellow", err=True)
    return retrieval.render()


def _project_memory_context(workspace_path: str) -> Tuple[str, Tuple[str, ...]]:
    """VERIFIED PROJECT MEMORY (kriya/control/project_memory.py through ``ProjectMemoryService``): the CURRENT, re-checked facts of THIS repository as reference text and
    the ids they carry. Same trust as learned knowledge: the caller hands the text to ``reference_context`` (fenced as untrusted, never joined to the goal). Memory can
    only add reference material - it never blocks, alters or authorizes a run - so a failure to read it is shown and the run goes on without it."""
    try:
        from kriya.application import ProjectMemoryService
        from kriya.context import RequestContext

        answer = ProjectMemoryService().reference(RequestContext.local(workspace_path), workspace_path)
    except Exception as error:  # noqa: BLE001 - memory is reference material only; any failure to read it must not stop a run (asserted by the memory tests)
        click.secho(f"Verified Project Memory not used: {type(error).__name__}: {error}", fg="yellow", err=True)
        return "", ()
    ids = tuple(answer["fact_ids"])
    if ids:
        click.secho(f"Verified Project Memory loaded: {len(ids)} fact(s) re-checked against the current files.", dim=True, err=True)
    return answer["text"], ids


def _remember_project(workspace_path: str, result: Any, reused: Tuple[str, ...], started_at: Optional[str] = None) -> None:
    """OBSERVE + VERIFY + STORE after a finished run (``ProjectMemoryService.record``). Only a COMPLETED run is observed (a knowledge-gap or needs-review answer is not a run
    outcome); a run that is not a verified success learns nothing and its candidate facts are counted as rejected. Observational: never alters the result or the exit code."""
    if not isinstance(result, dict) or not isinstance(result.get("run_id"), str):
        return
    try:
        from kriya.application import ProjectMemoryService
        from kriya.context import RequestContext

        answer = ProjectMemoryService().record(RequestContext.local(workspace_path), workspace_path, result["run_id"], {"result": result, "reused": list(reused), "started_at": started_at})
    except Exception as error:  # noqa: BLE001 - observational (asserted by the memory tests); the run's result stands whatever happens here
        click.secho(f"Verified Project Memory not updated: {type(error).__name__}: {error}", fg="yellow", err=True)
        return
    if answer["recorded"]:
        entry = answer["entry"]
        click.secho(f"Verified Project Memory: learned {len(entry['learned']) + len(entry['refreshed'])}, reused {len(entry['reused'])}, rejected {entry['rejected']}.", dim=True, err=True)


async def _dispatch_milestones(we: "WorkflowEngine", cfg: AppConfig, run_state: Any, workspace_path: str, **kwargs: Any) -> Dict[str, Any]:
    """MA7-C4 (2026-08-25 external review) - the milestone-DAG counterpart
    to _dispatch_generation above, closing the architectural split its own
    docstring didn't yet cover: `generate --from-milestones` previously
    called kriya.workflow.milestones.run_milestones() directly, bypassing
    WorkflowController (and therefore ControlState/the rest of the control
    plane) entirely, even when workflow_controller.enabled was true for
    every OTHER generate call. Same exact gate/shape as
    _dispatch_generation: with the packaged default (enabled=False) this
    is a pure passthrough to run_milestones(), identical to every call
    site before this change. Module-level, independently unit-testable,
    same reasoning as _dispatch_generation."""
    if cfg.workflow_controller.enabled:
        result = await WorkflowController(we).execute_milestones(run_state, workspace_path, **kwargs)
        return result.legacy_result
    from kriya.workflow.milestones import run_milestones
    return await run_milestones(we, run_state, workspace_path, **kwargs)


def _mark_run_in_progress(cfg: AppConfig, run_id: Optional[str], goal: str) -> None:
    """Overwrites a transient `knowledge_gap` trace row with an honest `in_progress`
    marker the instant a knowledge-gap retry actually starts executing the real
    generation run - so if that retry itself gets killed or times out (e.g. an eval
    harness's outer subprocess timeout) before ever reaching its own final `log_run()`
    call, the trace shows a real run that didn't finish, not the stale, terminal-
    sounding `knowledge_gap` status left behind by the initial gate check.

    Found live, 2026-08-12 (ignite_qpid_protocol via spikes/eval_harness): a real run
    that auto-confirmed past the knowledge gate, ran for the full 20-minute harness
    timeout (reaching multiple targeted retries and a fallback-model attempt) still
    left `report.py` showing "knowledge_gap, 0 attempts, 8.5s" as the only trace -
    genuinely misleading, not just imprecise, since it looks identical to a run that
    never proceeded past the gate at all. This is a narrower, still-open edge of the
    `trace_id_override` fix from 2026-08-07 (docs/design.md) - that fix makes the
    retry's own real trace row correctly supersede the transient one WHEN the retry
    completes; it does nothing for a retry that's killed before completing, which is
    exactly what happened here (twice, in the same session).

    Best-effort like every other trace write in this codebase - a failure here must
    never block the actual retry from proceeding."""
    from kriya.application import RunService
    from kriya.context import RequestContext

    RunService().mark_in_progress(RequestContext.local(None), cfg, run_id, goal)


@main.command()
@click.argument('goal', required=False)
@click.option('--file', '-f', type=click.Path(exists=True), help="Path to a text/markdown file containing the goal/prompt.")
@click.option('--yes', '-y', is_flag=True, default=False, help="Auto-approve all proposed code changes.")
@click.option('--knowledge-policy', type=click.Choice(['strict', 'warn', 'permissive']), default='warn', help="KnowledgeGuard policy for handling detected gaps.")
@click.option('--ack-knowledge-gap', multiple=True, help="Acknowledge specific coordinates (e.g. org.apache.ignite:ignite-core) to bypass check.")
@click.option('--resume', is_flag=True, default=False, help="Resume the most recently saved checkpoint for this workspace (only exists if a prior run was interrupted mid-Plan/Design/Developer).")
@click.option('--resume-id', default=None, help="Resume a specific checkpoint by run_id instead of the latest one.")
@click.option('--json', 'json_output', is_flag=True, default=False, help="Print only the final result as JSON on stdout - all progress/narrative output goes to stderr instead. For CI/scripting use.")
@click.option('--from-milestones', type=click.Path(exists=True), default=None, help="Execute a milestone plan file produced by `kriya plan-milestones` instead of a single goal - GOAL/--file are ignored.")
@click.option('--acceptance', type=click.Path(exists=True, dir_okay=False), default=None, help="Operator acceptance file (Python/pytest) whose cases prove the goal's behaviour requirements: each case carries @pytest.mark.kriya_requirement(\"REQ-n\"). Bound before generation; the only evidence that can close a behaviour requirement.")
@click.option('--acceptance-approval', type=click.Path(exists=True, dir_okay=False), default=None, help="Operator approval (JSON, outside the workspace) that the --acceptance suite is SUFFICIENT evidence for named GENERAL requirements - human authority, not a proof (B3). Every binding (goal, requirement text, acceptance digest, cases, runner contract, base revision) must match.")
@click.option('--requirements', 'requirements_file', type=click.Path(exists=True, dir_okay=False), default=None, help="Operator requirement contract (JSON kriya.requirements/1, outside the workspace): the complete, closed set of requirements that must close before success, instead of the requirements derived from the goal's sentences. The goal stays the planning context.")
@click.option('--requirement-disposition', 'requirement_disposition', type=click.Path(exists=True, dir_okay=False), default=None, help="Operator requirement disposition (JSON kriya.requirement_disposition/1, outside the workspace): statements or single claims the operator removes from the obligation set with a sealed reason (REJECTED_FALSE_PREMISE, HISTORICAL_CONTEXT, INFORMATIONAL_CONTEXT, OUT_OF_SCOPE). Bound to the goal, requirement set, exact text and base revision before any model call; reported, never satisfied; its digest joins the verification contract.")
@click.option('--verification-authority', 'verification_authority', type=click.Path(exists=True, dir_okay=False), default=None, help="Operator verification authority (JSON kriya.verification_authority/1 beside its assets, outside the workspace): a sealed external acceptance command Kriya runs under its containment against a copy of the candidate, covering the requirements it declares (operator sufficiency, never a proof). Bound before any model call; its digest joins the verification contract.")
@click.option('--mr-mode', 'mr_mode', type=click.Choice(['prepare', 'preflight', 'apply']), default=None,
              help="MR-2: run this repository's part of a multi-repository change: prepare (verify, persist, never apply), preflight (model-free "
                   "re-admission; READY_TO_APPLY) or apply (model-free replay, applies only under the global approval). Used by `kriya mr`.")
@click.option('--mr-set-digest', 'mr_set_digest', default=None, help="MR-2 apply: the approved repository-set digest (`kriya mr approve`).")
@click.option('--mr-write-path', 'mr_write_paths', multiple=True,
              help="MR-2: one repository-relative path of this repository's operator-authorized write scope (the MR manifest's write_paths; "
                   "repeatable). Plan validation refuses a plan that changes anything outside it. Set by `kriya mr`; requires --mr-mode.")
@click.option('--continue-clarification', 'continue_clarification', default=None, metavar='RUN_ID',
              help="GOAL-CLARIFICATION-001: continue a run that stopped with GOAL_CLARIFICATION_REQUIRED, after its answers were submitted "
                   "(`kriya clarify answer`). A NEW run: its goal is the stopped run's own (GOAL/--file are refused), its requirements are "
                   "re-derived from the goal plus the answers (REQ-C<n>) before planning, and it records continues_from=RUN_ID.")
@click.option('--launch-id', 'launch_id', default=None, hidden=True,
              help="GUI M6 (desktop host): run this goal as a recorded launch with this id. The goal is read from stdin; the run is non-interactive "
                   "(knowledge-policy strict, no auto-approval) and the launch is recorded in the workspace (kriya/control/launch.py). Requires --json.")
@click.pass_context
def generate(ctx: click.Context, goal: Optional[str], file: Optional[str], yes: bool, knowledge_policy: str, ack_knowledge_gap: tuple, resume: bool, resume_id: Optional[str], json_output: bool, from_milestones: Optional[str], acceptance: Optional[str], acceptance_approval: Optional[str], requirements_file: Optional[str], requirement_disposition: Optional[str], verification_authority: Optional[str], mr_mode: Optional[str] = None, mr_set_digest: Optional[str] = None, launch_id: Optional[str] = None,
             mr_write_paths: Tuple[str, ...] = (), continue_clarification: Optional[str] = None) -> None:
    """Run autonomous multi-agent pipeline to satisfy a goal."""
    if mr_write_paths and mr_mode is None:
        click.secho("Refused: --mr-write-path is the write scope of an MR run and requires --mr-mode.", fg="red", err=True)
        sys.exit(2)
    mr = {key: value for key, value in (("mr_mode", mr_mode), ("mr_set_digest", mr_set_digest),
                                        ("mr_write_paths", list(mr_write_paths) or None)) if value is not None}
    if mr and (launch_id is not None or resume or resume_id or from_milestones):
        click.secho("Refused: --mr-mode is its own run (no --launch-id, --resume, --resume-id or --from-milestones).", fg="red", err=True)
        sys.exit(2)
    if continue_clarification is not None:
        # GOAL-CLARIFICATION-001 dispositions: the goal is the stopped run's own; a closed requirement contract takes no clarification answers;
        # a milestone plan and an MR part are their own runs. --resume is allowed (a continuation that was interrupted resumes with the SAME
        # answers - the same effective goal identity the checkpoint bound).
        conflicts = [name for name, value in (("GOAL", goal if launch_id is None else None), ("--file", file), ("--from-milestones", from_milestones),
                                              ("--requirements", requirements_file), ("--mr-mode", mr_mode)) if value]
        if conflicts:
            click.secho(f"Refused: --continue-clarification cannot be combined with {', '.join(conflicts)} (the goal and its requirements come "
                        "from the stopped run and its answers).", fg="red", err=True)
            sys.exit(2)
    if launch_id is not None:
        _launched_generate(ctx, launch_id, goal, file, yes, knowledge_policy, ack_knowledge_gap, resume, resume_id, json_output, from_milestones,
                           acceptance, acceptance_approval, requirements_file, requirement_disposition, verification_authority,
                           continue_clarification=continue_clarification)
        return
    with GenerateOutput(json_output) as output:
        _generate_impl(ctx, goal, file, yes, knowledge_policy, ack_knowledge_gap,
                       resume, resume_id, json_output, from_milestones, output, acceptance=acceptance,
                       acceptance_approval=acceptance_approval, requirements_file=requirements_file,
                       verification_authority=verification_authority, requirement_disposition=requirement_disposition, mr=mr,
                       continue_clarification=continue_clarification)


def _launched_generate(ctx, launch_id, goal, file, yes, knowledge_policy, ack_knowledge_gap, resume, resume_id, json_output, from_milestones,
                       acceptance, acceptance_approval, requirements_file, requirement_disposition, verification_authority,
                       continue_clarification: Optional[str] = None) -> None:
    """GUI M6: `kriya generate` as a RECORDED, NON-INTERACTIVE launch for the desktop host.

    The real path is unchanged (`_generate_impl`); this adds only what a desktop launch needs around it: the goal comes from stdin (never argv),
    the preflight is re-resolved HERE (the host's copy is never trusted), the launch record exists before the workflow starts - so even a
    refused or failing launch is linked to its workspace - and it is sealed whatever happens. Nothing is auto-approved: no -y, knowledge
    policy strict, and an approval prompt finds no terminal and stops the run."""
    from kriya.application import KNOWLEDGE_POLICY, RunService
    from kriya.context import RequestContext
    from kriya.context.workspace_identity import canonical_workspace, workspace_identity
    from kriya.control.launch import LaunchRefused, LaunchSession, validate_goal
    from kriya.kup import (
        execution as kup_execution,  # the toolchain probe the preflight is handed (O2: through the client)
    )

    extra = [name for name, value in (("GOAL", goal), ("--file", file), ("--yes", yes), ("--resume", resume), ("--resume-id", resume_id),
                                      ("--from-milestones", from_milestones), ("--acceptance", acceptance), ("--acceptance-approval", acceptance_approval),
                                      ("--requirements", requirements_file), ("--requirement-disposition", requirement_disposition),
                                      ("--verification-authority", verification_authority), ("--ack-knowledge-gap", ack_knowledge_gap)) if value]
    if not json_output or extra or knowledge_policy != "warn":
        raise click.UsageError("--launch-id takes the goal on stdin and requires --json; it cannot be combined with "
                               + ", ".join(extra or ["--knowledge-policy (a launch is always strict)"]))
    # D2 M2: the private review channel is the host's inherited socket at fd 3. It is taken over (and made non-inheritable) BEFORE anything else can spawn a
    # process; a launch started without one has no way to be approved - its reviews are not offered (UNAVAILABLE -> approval_required), never a file fallback.
    from kriya.control.review_channel import ChannelUnavailable, open_review_channel_from_fd
    try:
        review_channel = open_review_channel_from_fd()
    except ChannelUnavailable as unavailable:
        review_channel = None
        logging.getLogger(__name__).warning("Launch %s: no private review channel (%s); no review can be answered", launch_id, unavailable.code)
    with GenerateOutput(True) as output:
        session = None
        try:
            workspace = canonical_workspace(os.getcwd())
            if continue_clarification is not None:
                # GOAL-CLARIFICATION-001: the continuation's goal is the stopped run's own, read from the human-decision store (a host restarted
                # since the stop does not have it); stdin is not read.
                from kriya.workflow.goal_clarification import ClarificationError, bind_continuation
                try:
                    goal_text = validate_goal(bind_continuation(workspace, continue_clarification).goal)
                except ClarificationError as refused:
                    raise LaunchRefused(refused.code, refused.message) from refused
            else:
                goal_text = validate_goal(sys.stdin.read(16001))
            preflight = RunService().build_preflight(RequestContext.local(workspace, request_id=launch_id), workspace, None,
                                                     tool_visibility=kup_execution.tool_visibility)
            session = LaunchSession(workspace, workspace_identity(workspace), launch_id, goal_text, preflight,
                                    {"knowledge_policy": KNOWLEDGE_POLICY, "interactive": False})
            session.attach_review_channel(review_channel)
            session.open()
            if continue_clarification is not None:
                # Recorded only once the continuation's launch is open (a refused launch leaves the stopped run offered as pending).
                from kriya.workflow.goal_clarification import ClarificationError, mark_continued
                try:
                    mark_continued(workspace, continue_clarification, launch_id)
                except (ClarificationError, OSError) as unmarked:   # informational record only: the run itself is unaffected
                    logger.warning(f"goal clarification: continuation of {continue_clarification} not recorded: {unmarked}")
        except LaunchRefused as refusal:
            output.result = {"status": "refused", "quality_gates_passed": False, "code": refusal.code, "error": refusal.message, "launch_id": launch_id}
            sys.exit(2)
        if not preflight["ready"]:
            first = preflight["blockers"][0]
            output.result = {"status": "refused", "quality_gates_passed": False, "code": first["code"], "error": first["message"],
                             "launch_id": launch_id, "blockers": preflight["blockers"]}
            session.finish(2, output.result, None)
            sys.exit(2)
        exit_code, failure = 0, None
        try:
            _generate_impl(ctx, goal_text, None, False, KNOWLEDGE_POLICY, (), False, None, True, None, output,
                           continue_clarification=continue_clarification)
        except SystemExit as stop:
            exit_code = stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)
            raise
        except BaseException as error:  # KeyboardInterrupt (the terminal's Ctrl-C) included: sealed, then propagated
            exit_code, failure = (130 if isinstance(error, KeyboardInterrupt) else 1), f"{type(error).__name__}: {error}"
            raise
        finally:
            session.finish(exit_code, output.result, failure)


def _bind_requirement_contract(cfg: AppConfig, contract_path: str, requirement_goal: str) -> Any:
    """GR-R1A: reads, validates and stores the operator's explicit requirement
    contract before any model call, bound to ``requirement_goal``. Raises
    RequirementContractError."""
    from kriya.core.state_paths import resolve_state_directory
    from kriya.workflow.requirement_contract import load_requirement_contract

    return load_requirement_contract(contract_path, requirement_goal, state_root=resolve_state_directory(cfg)[0],
                                     workspace=os.getcwd())


def _bind_acceptance(cfg: AppConfig, acceptance_path: str, requirement_goal: str, contract: Any = None, clarifications: Tuple[str, ...] = ()) -> Any:
    """FS-1C2 B2-a: reads, validates and stores the operator's acceptance file
    before any model call, bound to the requirements derived from
    ``requirement_goal`` (the goal the run verifies: the direct goal, or a
    milestone plan's original goal). Raises AcceptanceError on refusal."""
    from kriya.core.state_paths import resolve_state_directory
    from kriya.workflow.acceptance_oracle import load_acceptance
    from kriya.workflow.requirement_contract import requirement_set_for

    return load_acceptance(acceptance_path, requirement_set_for(requirement_goal, contract, clarifications),
                           resolve_state_directory(cfg)[0])


VERIFICATION_AUTHORITY_SOURCE_CONFLICT = "VERIFICATION_AUTHORITY_SOURCE_CONFLICT"


def _verification_authority_selection(cfg: Any, cli_path: Optional[str]) -> Optional[Tuple[str, Optional[str]]]:
    """Which sealed verification authority this run binds, from its ONE source: ``(manifest path, expected sha256 or None)``, or None
    when there is none. The sources are the operator-approved configuration section (``verification_authority``: SEC-009 has already
    refused it unless approved, and its ``sha256`` must match the manifest's bytes) and the explicit ``--verification-authority`` (no
    expected digest: the operator names the file on the command line). Both at once is a typed refusal
    (VERIFICATION_AUTHORITY_SOURCE_CONFLICT): there is no precedence between two operator statements. Raises AuthorityBundleError."""
    from kriya.config.config import VerificationAuthorityConfig
    from kriya.workflow.authority_bundle import AuthorityBundleError

    configured = getattr(cfg, "verification_authority", None)
    if not isinstance(configured, VerificationAuthorityConfig):
        return (cli_path, None) if cli_path else None
    if cli_path:
        raise AuthorityBundleError(
            VERIFICATION_AUTHORITY_SOURCE_CONFLICT,
            "this folder's approved configuration already selects a verification authority (verification_authority.manifest) and "
            "--verification-authority names one too; remove one of them (neither overrides the other)")
    return configured.manifest, configured.sha256


def _bind_verification_authority(cfg: AppConfig, authority_path: str, requirement_goal: str, workspace: str,
                                 contract: Any = None, *, expected_sha256: Optional[str] = None, clarifications: Tuple[str, ...] = ()) -> Any:
    """VERIFICATION-CONTRACT-003 (D2): reads, validates and stores the
    operator's sealed external verification authority before any model call,
    bound to the goal, the authoritative requirement set, the workspace's
    HEAD and the project's language. ``expected_sha256`` is the approved
    configuration's digest of the manifest (None for the command-line
    source). Raises AuthorityBundleError."""
    from kriya.core.state_paths import resolve_state_directory
    from kriya.workflow.authority_bundle import load_authority_bundle
    from kriya.workflow.requirement_contract import requirement_set_for
    from kriya.workflow.workflow import _project_language, _workspace_head, admission_tracked_workspace_paths

    return load_authority_bundle(
        authority_path, requirement_set_for(requirement_goal, contract, clarifications), requirement_goal,
        state_root=resolve_state_directory(cfg)[0], workspace=workspace, base_revision=_workspace_head(workspace),
        project_language=_project_language(admission_tracked_workspace_paths(workspace)),
        expected_sha256=expected_sha256,
    )


def _bind_approval(cfg: AppConfig, approval_path: str, requirement_goal: str, acceptance: Any,
                   contract: Any = None, clarifications: Tuple[str, ...] = ()) -> Any:
    """FS-1C2 B3: reads, validates and stores the operator's approval before
    any model call, bound to this goal's requirements, the bound acceptance
    artifact and the workspace's base revision. Raises AcceptanceError."""
    from kriya.core.state_paths import resolve_state_directory
    from kriya.workflow.acceptance_approval import load_approval
    from kriya.workflow.requirement_contract import requirement_set_for
    from kriya.workflow.worktree import git_read_lines

    workspace = os.getcwd()
    try:
        base_revision = git_read_lines(workspace, "rev-parse", "HEAD")[0]
    except Exception:  # no repository: no base to bind; load_approval refuses
        base_revision = None
    return load_approval(approval_path, requirement_set_for(requirement_goal, contract, clarifications), acceptance,
                         state_root=resolve_state_directory(cfg)[0], workspace=workspace, base_revision=base_revision)


def _bind_requirement_disposition(cfg: AppConfig, disposition_path: str, requirement_goal: str, workspace: str,
                                  contract: Any = None, clarifications: Tuple[str, ...] = ()) -> Any:
    """BACKEND-READINESS-004 (D3): reads, validates and stores the operator's
    sealed requirement disposition before any model call, bound to the goal,
    the authoritative requirement set, each statement's exact text and the
    workspace's HEAD. Raises RequirementDispositionError."""
    from kriya.core.state_paths import resolve_state_directory
    from kriya.workflow.requirement_contract import requirement_set_for
    from kriya.workflow.requirement_disposition import load_requirement_dispositions
    from kriya.workflow.workflow import _workspace_head

    return load_requirement_dispositions(
        disposition_path, requirement_set_for(requirement_goal, contract, clarifications), requirement_goal,
        state_root=resolve_state_directory(cfg)[0], workspace=workspace, base_revision=_workspace_head(workspace),
    )


def _delivered(res: Dict[str, Any]) -> list:
    """The files a result says the workspace now holds: an enforce result's ``delivered_files`` (RUN5-RESULT-FILES-TRUTH-001), a direct result's ``files``."""
    return list(res["delivered_files"] if "delivered_files" in res else res.get("files") or [])


@main.group(name="clarify")
def clarify_group() -> None:
    """GOAL-CLARIFICATION-001: show and answer the questions of a run that stopped with GOAL_CLARIFICATION_REQUIRED."""


@clarify_group.command(name="show")
@click.argument("run_id")
@click.option("--workspace", default=None, help="The workspace (default: the current directory).")
@click.option("--json", "json_output", is_flag=True, default=False, help="Print the question set (and submitted answers) as JSON.")
def clarify_show(run_id: str, workspace: Optional[str], json_output: bool) -> None:
    from kriya.context.workspace_identity import canonical_workspace
    from kriya.workflow.goal_clarification import ClarificationError, clarification_status

    try:
        view = clarification_status(canonical_workspace(workspace or os.getcwd()), run_id)
    except ClarificationError as error:
        click.secho(f"[Goal clarification] {error}", fg="red", err=True)
        sys.exit(1)
    if json_output:
        click.echo(json.dumps(view, indent=2, sort_keys=True))
        return
    _echo_goal_clarification({"failure_type": view["questions"]["status"], "run_id": run_id,
                              "goal_clarification": {"asked": view["questions"]["questions"]}, "error": f"Status: {view['status']}"})


@clarify_group.command(name="answer")
@click.argument("run_id")
@click.option("--answers", "answers_path", required=True, type=click.Path(dir_okay=False, allow_dash=True),
              help="JSON list of {question_id, option_id} or {question_id, text}; '-' reads stdin. Every question needs exactly one answer.")
@click.option("--workspace", default=None, help="The workspace (default: the current directory).")
def clarify_answer(run_id: str, answers_path: str, workspace: Optional[str]) -> None:
    """Records the answers ONCE (the person's decisions; never a security approval). Then: kriya generate --continue-clarification RUN_ID."""
    from kriya.context.workspace_identity import canonical_workspace
    from kriya.workflow.goal_clarification import ClarificationError, submit_answers

    try:
        raw = sys.stdin.read() if answers_path == "-" else open(answers_path, encoding="utf-8").read()
        answers = json.loads(raw)
    except (OSError, ValueError) as error:
        click.secho(f"[Goal clarification] the answers could not be read: {error}", fg="red", err=True)
        sys.exit(1)
    try:
        stored = submit_answers(canonical_workspace(workspace or os.getcwd()), run_id, answers)
    except ClarificationError as error:
        click.secho(f"[Goal clarification] {error}", fg="red", err=True)
        sys.exit(1)
    click.secho(f"Answers recorded for run {run_id} (sha256 {stored['answers_digest'][:12]}). "
                f"Continue with: kriya generate --continue-clarification {run_id}", fg="green")


def _echo_goal_clarification(res: Dict[str, Any]) -> None:
    """GOAL-CLARIFICATION-001: the typed stop - nothing was generated; the questions, and how to answer and continue."""
    info = res.get("goal_clarification") or {}
    click.secho(f"Result: {res.get('failure_type')} - nothing was generated or changed.", bold=True, fg="yellow")
    click.echo(str(res.get("error") or ""))
    for question in info.get("asked") or []:
        click.secho(f"\n  [{question.get('id')}] {question.get('question')}", bold=True)
        if question.get("why"):
            click.echo(f"      why: {question['why']}")
        if question.get("goal_quote"):
            click.echo(f"      about: \"{question['goal_quote']}\"")
        for option in question.get("options") or []:
            click.echo(f"      option {option.get('id')}: {option.get('label')}  (suggested by the model)")
    if res.get("failure_type") == "GOAL_CLARIFICATION_REQUIRED" and res.get("run_id"):
        click.secho(f"\nAnswer with: kriya clarify answer {res['run_id']} --answers <answers.json>   "
                    "([{\"question_id\": \"q1\", \"option_id\": \"o1\"} | {\"question_id\": \"q1\", \"text\": \"...\"}])", fg="cyan")
        click.secho(f"Then continue with: kriya generate --continue-clarification {res['run_id']}", fg="cyan")


def _echo_needs_review(res: Dict[str, Any]) -> None:
    """A result that is neither a pass nor a plain failure (RDCG-B-001). Only the files the result says were DELIVERED are described as written: an enforce
    result carries ``delivered_files`` (its terminal commit's own record, RUN5-RESULT-FILES-TRUTH-001) - an enforce run that stopped for review before its
    terminal commit discarded its candidate and wrote nothing, whatever its ``files`` (B1 run 5). A direct result's files were written by the workflow.
    A terminal commit that did not commit (W3-6) claims nothing as written."""
    click.secho("Quality Gates: NOT CONFIRMED (needs review)", bold=True, fg="red")
    # W3-6: "written" is true only when the commit is confirmed. A terminal commit that did NOT commit (``workspace_commit_failure``) leaves the candidate's files out of
    # the workspace (UNCHANGED) or in an unknown state (UNCERTAIN), so they are never described as written; the commit-failure report says what is true.
    if res.get("workspace_commit_failure"):
        _print_workspace_commit_failure(res)
    elif _delivered(res):
        click.secho(f"Files written to workspace: {', '.join(str(f) for f in _delivered(res))}", fg="yellow")
    elif res.get("files"):
        click.secho(f"Candidate files NOT applied to workspace (the run stopped before its terminal commit): {', '.join(str(f) for f in res['files'])}",
                    fg="yellow")
    for error in res.get("post_commit_persistence_errors") or []:
        click.secho(f"Run record problem ({error.get('operation')}): {error.get('error')}", fg="yellow")
    if res.get("error"):
        click.secho(str(res["error"]), fg="yellow")
    if res.get("recovery_command"):
        click.secho(f"Before the next run on this workspace, run: {res['recovery_command']}", bold=True, fg="yellow")


def _terminal_answer(raw: str) -> Any:
    """The answer to a CHANGE-approval prompt, from the UNSTRIPPED line read: only an explicit `y`/`yes` approves (the plain bool True) and only an explicit `n`/`no` is the person's decline (False).
    Nothing else is a decision: end of file (`""`), a bare Enter, or text that is neither - the `[y/n]` prompt shows no default, so no default is taken - is
    `ApprovalOutcome.unavailable_because(APPROVAL_DECISION_NOT_RECORDED)`, reported as approval_required, never an approval and never a human decline (owner decision 2026-10-23, RDCG-D-003)."""
    answer = raw.strip().lower()
    if answer in ("y", "yes"):
        return True
    if answer in ("n", "no"):
        return False
    return ApprovalOutcome.unavailable_because(APPROVAL_DECISION_NOT_RECORDED)


def _confirm_change(prompt: str) -> Any:
    """The terminal's answer to a CHANGE-approval prompt (`generate`, `proposal execute`, the `fix` fallback), read through `_terminal_answer`. Input that ends (click raises Abort for end of
    file / closed stdin, and for an intercepted Ctrl-C) is not a decision either: UNAVAILABLE, never an approval."""
    try:
        raw = click.prompt(f"{prompt} [y/n]", default="", show_default=False, prompt_suffix=": ")
    except click.Abort:
        click.echo("")
        return ApprovalOutcome.unavailable_because(APPROVAL_DECISION_NOT_RECORDED)
    return _terminal_answer(raw)


def _fix_approval_decision(diffs: List[Dict[str, str]], reason: str, yes: bool) -> Any:
    """The `kriya fix` approval callback (module level so its behaviour is tested directly): the diffs, then `-y` or the controlling terminal; a missing terminal falls back to a click prompt."""
    click.secho(f"\n[HUMAN REVIEW GATE REQUIRED]: {reason}", bold=True, fg="yellow")
    for diff in diffs:
        click.secho(f"File: {diff['filepath']}", bold=True)
        click.echo(diff['content'])
    if yes:
        click.secho("Auto-approving patch application (-y / --yes specified).", fg="green")
        return True
    try:
        with open("/dev/tty", "r") as tty:
            sys.stdout.write("Apply these changes to your active workspace? [y/n]: ")
            sys.stdout.flush()
            return _terminal_answer(tty.readline())
    except KeyboardInterrupt:  # an intercepted Ctrl-C is no decision (the click prompt reads it the same way)
        click.echo("")
        return ApprovalOutcome.unavailable_because(APPROVAL_DECISION_NOT_RECORDED)
    except Exception:
        return _confirm_change("Apply these changes to your active workspace?")


def _approval_decision(files: List[Dict[str, str]], reason: str, yes: bool) -> Any:
    """The `kriya generate` approval callback (module level so its behaviour is tested directly, not by reading its source).

    Inside a desktop launch (`--launch-id`): a CHANGE (non-empty change set) is held as a durable pending review and the awaitable that resolves to the human's decision (an
    ApprovalOutcome) is returned - the change gate awaits it. Every other approval (an empty change set: knowledge gap, runtime command, policy action; or a change whose review
    could not be recorded) cannot be put to anyone: the launch answers `ApprovalOutcome.unavailable_because(APPROVAL_LAUNCH_CANNOT_ASK)` WITHOUT prompting, never a bare False. That
    is NOT a human decline - nobody was asked - and the callers report it as "approval required and not available", not as a human rejection. `--yes` can never take effect inside a
    launch (the launch refuses it, and this returns before consulting it). Outside a launch it is the terminal behaviour (a plain bool: True approves, False is the person's no); anything but an explicit y/n (end of file / closed stdin, a bare Enter, an intercepted Ctrl-C) is UNAVAILABLE, never either."""
    from kriya.control.launch import (
        note_approval_required,  # GUI M7: recorded when a desktop launch reaches a human decision it cannot take
        request_change_approval,  # GUI final: a desktop launch's CHANGE review, answered over the launch's private review channel (D2 M2)
    )
    awaiting = request_change_approval(files, reason)
    if awaiting is not None:
        return awaiting
    if note_approval_required("change_approval" if files else "other_approval", reason, {"files": [str(f.get("filepath", "")) for f in files][:50]}):
        return ApprovalOutcome.unavailable_because(APPROVAL_LAUNCH_CANNOT_ASK)  # a desktop launch never approves on its own and never prompts: nothing is approved and nobody declined
    # OI-146 (owner decision 2026-10-20): the diff lines are the approval surface and are shown as they are; the reason is
    # display text and goes through the one redaction owner (the same rule as `kriya proposal execute`'s prompt).
    if yes:
        click.secho(f"\n[Auto-Approving] Reason: {redact_text(reason)}", bold=True, fg="green")
        return True

    click.secho(f"\n[Escalation Review Needed] Reason: {redact_text(reason)}", bold=True, fg="yellow")
    for f in files:
        filepath = f.get("filepath", "")
        content = f.get("content", "")
        click.secho(f"\n--- Proposed changes for: {filepath} ---", bold=True, fg="cyan")
        lines = content.splitlines()
        click.echo("\n".join(lines[:15]))
        if len(lines) > 15:
            click.echo(f"... and {len(lines) - 15} more lines.")
    return _confirm_change("\nDo you approve applying these changes to the codebase?")


def _runtime_command_decision(subject: Any, yes: bool) -> Any:
    """The `kriya generate` answer to a RUNTIME-COMMAND review (a subject distinct from a source change). Inside a desktop launch it is held as a typed pending review and the awaitable
    that resolves to the human's decision is returned; a launch that cannot hold the review declines (recorded as approval required). Outside a launch it is the terminal behaviour,
    unchanged (the same prompt text, `--yes`).

    S2d (OI-153, owner decision (c)): commands whose exact bytes carry a secret the redaction owner recognises are never offered for review - shown raw they disclose
    it, shown redacted they are not what runs. Inside a launch the refusal is recorded with the REDACTED commands and the fingerprint of the exact bytes (never the raw
    command, nor the reason text that quotes it); in a terminal the person is told why and is not asked. `--yes` outside a launch (the operator's own authority) is
    unchanged in what it may run; its line is redacted display text."""
    from kriya.control.launch import note_approval_required, request_runtime_command_approval
    from kriya.policy.approval import RUNTIME_COMMAND_SECRET_REFUSAL, RuntimeCommandDecision, commands_carry_secret

    if commands_carry_secret(subject.commands):
        shown = [" ".join(redact_value(list(c))) for c in subject.commands][:10]
        if note_approval_required("runtime_command", RUNTIME_COMMAND_SECRET_REFUSAL, {"commands": shown, "command_fingerprint": subject.fingerprint}):
            return RuntimeCommandDecision(None)
        if not yes:
            click.secho(f"\n[Runtime command not offered for review] {RUNTIME_COMMAND_SECRET_REFUSAL}", bold=True, fg="yellow")
            click.echo("\n".join(f"  {line}" for line in shown))
            return RuntimeCommandDecision(None)
    awaiting = request_runtime_command_approval(subject)
    if awaiting is not None:
        return awaiting
    if note_approval_required("runtime_command", subject.reason, {"commands": [" ".join(c) for c in subject.commands][:10]}):
        return RuntimeCommandDecision(None)
    return RuntimeCommandDecision(subject.fingerprint if classify_approval_answer(_approval_decision([], subject.reason, yes)).approved else None)


def _verifier_repair_decision(subject: Any, yes: bool) -> Any:
    """The `kriya generate` answer to a VERIFIER-DEFECT REPAIR AUTHORIZATION (owner rulings 2026-11-13; a third subject: a person's semantic decision that ONE exact
    verifier conflicts with the canonical contract). Inside a desktop launch it is held as a typed pending review and the awaitable that resolves to the human's
    decision is returned; a launch that cannot hold it authorizes nothing. Outside a launch the person is shown the deterministic evidence in the terminal and asked.

    `--yes` NEVER authorizes: it is the operator's standing consent to apply and run what Kriya proposes, not a judgement about this verifier, so an unattended
    `--yes` run keeps today's routing (no repair). Anything but an explicit yes at the prompt authorizes nothing."""
    from kriya.control.launch import launch_active, request_verifier_repair_authorization
    from kriya.policy.approval import VERIFIER_REPAIR_NOTICE, VERIFIER_REPAIR_QUESTION, VerifierRepairDecision

    awaiting = request_verifier_repair_authorization(subject)
    if awaiting is not None:
        return awaiting
    if launch_active() or yes:
        return VerifierRepairDecision(None)
    click.secho("\n[Verifier repair authorization] A verifier failed against the repaired code.", bold=True, fg="yellow")
    click.echo(VERIFIER_REPAIR_NOTICE)
    click.secho("\n--- Canonical contract ---", bold=True, fg="cyan")
    click.echo(subject.contract_text)
    for path, source in subject.verifier_sources:
        click.secho(f"\n--- Verifier under review: {path} ---", bold=True, fg="cyan")
        click.echo(source)
    click.secho("\n--- Result against the code BEFORE its repair ---", bold=True, fg="cyan")
    click.echo(redact_text(subject.pre_repair_outcome))
    click.secho(f"\n--- Result against the REPAIRED code ({subject.replay_failure_type or 'gate'}) ---", bold=True, fg="cyan")
    click.echo(redact_text(subject.replay_outcome))
    answer = classify_approval_answer(_confirm_change(f"\n{VERIFIER_REPAIR_QUESTION}"))
    return VerifierRepairDecision(subject.fingerprint if answer.approved else None)


def _launch_is_active() -> bool:
    from kriya.control.launch import launch_active
    return launch_active()


def _plan_review_decision(subject: Any) -> Any:
    """PLAN-REVIEW-001: inside a desktop launch, the awaitable that resolves to the person's PlanReviewDecision; a launch that cannot hold the review yields NO
    decision (the run stops before any generation, never continues unconfirmed). Outside a launch (CLI, CI, qualification) None: never asked, the run continues
    exactly as before."""
    from kriya.control.launch import launch_active, request_plan_review
    from kriya.policy.approval import APPROVAL_LAUNCH_CANNOT_ASK, PlanReviewDecision

    awaiting = request_plan_review(subject)
    if awaiting is not None:
        return awaiting
    return PlanReviewDecision.none(APPROVAL_LAUNCH_CANNOT_ASK) if launch_active() else None


def _verifier_semantic_decision(subject: Any, yes: bool) -> Any:
    """The `kriya generate` answer to a VERIFIER SEMANTIC REVIEW (VERIFIER-SEMANTIC-REVIEW-001; a fourth subject: a person's decision whether ONE exact initial
    verifier's expectation is correct under the canonical contract). Inside a desktop launch it is held as a typed pending review and the awaitable that resolves
    to the decision is returned; a launch that cannot hold it yields no decision. Outside a launch the person is shown the evidence and types one of the three
    words.

    `--yes` NEVER decides (standing consent to apply and run is not a judgement about this verifier). Anything but one of the three exact words - EOF, a bare
    Enter, Ctrl-C, another word - is NO decision; it is never read as ``cannot_decide``, which is a real answer."""
    from kriya.control.launch import launch_active, request_verifier_semantic_review
    from kriya.policy.approval import (
        APPROVAL_DECISION_NOT_RECORDED,
        APPROVAL_LAUNCH_CANNOT_ASK,
        EXPECTATION_INVALID,
        REVIEW_PHASE_FAILING,
        VERIFIER_SEMANTIC_DECISIONS,
        VERIFIER_SEMANTIC_FAILING_IDENTITY_UNAVAILABLE,
        VERIFIER_SEMANTIC_FAILING_QUESTION,
        VERIFIER_SEMANTIC_NOT_ASKED,
        VERIFIER_SEMANTIC_NOTICE,
        VERIFIER_SEMANTIC_QUESTION,
        VERIFIER_SEMANTIC_RATIONALE_MAX_CHARS,
        VERIFIER_SEMANTIC_RATIONALE_MISSING,
        VERIFIER_SEMANTIC_RATIONALE_QUESTION,
        VerifierSemanticDecision,
        verifier_semantic_rationale,
    )

    awaiting = request_verifier_semantic_review(subject)
    if awaiting is not None:
        return awaiting
    if launch_active():
        return VerifierSemanticDecision.none(APPROVAL_LAUNCH_CANNOT_ASK)
    if yes:
        return VerifierSemanticDecision.none(VERIFIER_SEMANTIC_NOT_ASKED)
    failing = subject.review_phase == REVIEW_PHASE_FAILING
    click.secho(f"\n[Verifier semantic review] A generated verifier {'FAILED' if failing else 'PASSED'}; neither outcome is the truth about the contract.",
                bold=True, fg="yellow")
    click.echo(VERIFIER_SEMANTIC_NOTICE)
    # VERIFIER-SEMANTIC-FAILING-EXPECTATION-001: what the decision is ABOUT comes first - the failing test(s) the gate's structured report named,
    # each with the report's own detail. When the report named none that is said; nothing is inferred from the output text.
    question = VERIFIER_SEMANTIC_QUESTION
    if failing:
        click.secho("\n--- FAILING expectation(s) this decision is about ---", bold=True, fg="red")
        if subject.failing_expectations:
            question = VERIFIER_SEMANTIC_FAILING_QUESTION
            for identity, detail in subject.failing_expectations:
                click.echo(f"  {identity}")
                click.echo(f"      {detail or '(the report carries no detail for this test; see the gate output below)'}")
            click.echo("Every other test of this verifier passed or did not run; this decision is not about them.")
        else:
            click.echo(VERIFIER_SEMANTIC_FAILING_IDENTITY_UNAVAILABLE)
    click.secho("\n--- Canonical contract ---", bold=True, fg="cyan")
    click.echo(subject.contract_text)
    for label, items in (("Acceptance criteria", subject.acceptance_criteria), ("Global invariants", subject.invariants)):
        if items:
            click.secho(f"\n--- {label} of this verifier unit ---", bold=True, fg="cyan")
            for item_id, text in items:
                click.echo(f"  {item_id}: {text}")
    for path, source in subject.verifier_sources:
        click.secho(f"\n--- Verifier under review: {path} ---", bold=True, fg="cyan")
        click.echo(source)
    if subject.outcome:
        click.secho("\n--- The verifier's deterministic gate output ---", bold=True, fg="cyan")
        click.echo(redact_text(subject.outcome))
    try:
        typed = click.prompt(f"\n{question}\nType one of: {', '.join(VERIFIER_SEMANTIC_DECISIONS)}", default="", show_default=False)
    except (click.Abort, EOFError, KeyboardInterrupt):
        typed = ""
    word = typed.strip() if isinstance(typed, str) else ""
    if word not in VERIFIER_SEMANTIC_DECISIONS:
        return VerifierSemanticDecision.none(APPROVAL_DECISION_NOT_RECORDED)
    if word != EXPECTATION_INVALID:
        return VerifierSemanticDecision.decided_as(word, subject.fingerprint)
    # VERIFIER-REGENERATION-BLIND-001: expectation_invalid permits ONE regeneration, which needs to know what to correct. One focused follow-up;
    # a blank, over-long or multi-line answer is NO decision (never a blind regeneration, and nothing is written in the person's place).
    try:
        reason = click.prompt(f"\n{VERIFIER_SEMANTIC_RATIONALE_QUESTION}\nRationale (one line, at most {VERIFIER_SEMANTIC_RATIONALE_MAX_CHARS} characters)",
                              default="", show_default=False)
    except (click.Abort, EOFError, KeyboardInterrupt):
        reason = ""
    rationale = verifier_semantic_rationale(reason)
    if rationale is None:
        return VerifierSemanticDecision.none(VERIFIER_SEMANTIC_RATIONALE_MISSING)
    return VerifierSemanticDecision.decided_as(word, subject.fingerprint, rationale)


def _generate_impl(ctx, goal, file, yes, knowledge_policy, ack_knowledge_gap,
                   resume, resume_id, json_output, from_milestones, output, acceptance=None,
                   acceptance_approval=None, requirements_file=None, verification_authority=None,
                   requirement_disposition=None, mr=None, continue_clarification=None):
    mr_options = dict(mr or {})
    # GOAL-CLARIFICATION-001: a continuation is bound BEFORE anything else: its goal and answers are the stopped run's, and every authority below
    # binds the EFFECTIVE goal identity (goal + answers).
    clarifications = None
    if continue_clarification is not None:
        from kriya.workflow.goal_clarification import ClarificationError, bind_continuation
        try:
            clarifications = bind_continuation(os.getcwd(), continue_clarification)
        except ClarificationError as e:
            click.secho(f"[Goal clarification refused] {e}", bold=True, fg="red")
            output.fail_with(e)
            sys.exit(1)
        goal, file = clarifications.goal, None
        click.secho(f"Continuing run {continue_clarification} with {len(clarifications.answers)} answered decision(s) "
                    f"(round {clarifications.round}; answers sha256 {clarifications.answers_digest[:12]})", dim=True, err=True)
    clarification_texts = clarifications.statements if clarifications is not None else ()     # MR-2: mr_mode / mr_set_digest, handed to the enforce run unchanged (kriya/workflow/mr_prepare.py)
    if from_milestones:
        pass  # goal text lives inside the milestone plan file - nothing to resolve here
    elif file:
        try:
            with open(file, "r", encoding="utf-8") as fh:
                goal = fh.read()
        except Exception as e:
            click.secho(f"Failed to read goal file: {e}", fg="red")
            output.fail_with(e)
            sys.exit(1)
    elif not goal:
        if not sys.stdin.isatty():
            goal = sys.stdin.read()
        else:
            click.secho("Error: Missing argument 'GOAL' or '--file' option.", fg="red")
            sys.exit(1)

    cfg: AppConfig = _workflow_config(ctx.obj['config'], resume=resume, resume_id=resume_id, workspace=os.getcwd(),
                                      milestone_plan=from_milestones)

    acceptance_artifact = None
    approval_artifact = None
    contract_artifact = None
    requirement_goal = goal
    if from_milestones and (acceptance or requirements_file):
        try:
            with open(from_milestones, "r", encoding="utf-8") as fh:
                requirement_goal = json.load(fh)["original_goal"]
        except (OSError, ValueError, KeyError) as e:
            click.secho(f"[Milestone plan refused] {e}", bold=True, fg="red")
            output.fail_with(e)
            sys.exit(1)
    if requirements_file:
        # GR-R1A: the operator's closed requirement set, bound before any model
        # call and before the acceptance file (whose ids must resolve in it).
        from kriya.workflow.requirement_contract import RequirementContractError
        try:
            contract_artifact = _bind_requirement_contract(cfg, requirements_file, requirement_goal or "")
        except RequirementContractError as e:
            click.secho(f"[Requirement contract refused] {e}", bold=True, fg="red")
            output.fail_with(e)
            sys.exit(1)
        click.secho(f"Requirement contract bound: {contract_artifact.source_name} sha256 "
                    f"{contract_artifact.digest[:12]} ({len(contract_artifact.requirement_set.requirements)} "
                    f"requirement(s), closed set: {', '.join(contract_artifact.requirement_set.ids)})",
                    dim=True, err=True)
    if acceptance_approval and not acceptance:
        click.secho("[Acceptance approval refused] --acceptance-approval needs the --acceptance suite it approves",
                    bold=True, fg="red")
        output.fail("--acceptance-approval without --acceptance")
        sys.exit(1)
    if acceptance:
        from kriya.workflow.acceptance_oracle import AcceptanceError
        try:
            acceptance_artifact = _bind_acceptance(cfg, acceptance, requirement_goal, contract_artifact, clarification_texts)
            if acceptance_approval:
                approval_artifact = _bind_approval(cfg, acceptance_approval, requirement_goal, acceptance_artifact,
                                                   contract_artifact, clarification_texts)
        except (AcceptanceError, OSError, ValueError, KeyError) as e:
            click.secho(f"[Acceptance file refused] {e}", bold=True, fg="red")
            output.fail_with(e)
            sys.exit(1)
        click.secho(f"Acceptance file bound: {acceptance_artifact.source_name} sha256 "
                    f"{acceptance_artifact.digest[:12]} ({len(acceptance_artifact.cases)} case(s) for "
                    f"{', '.join(acceptance_artifact.requirement_ids)})", dim=True, err=True)

    authority_bundle = None
    from kriya.workflow.authority_bundle import AuthorityBundleError
    try:
        # the ONE source of this run's authority: the approved configuration section or --verification-authority, never both
        authority_selection = _verification_authority_selection(cfg, verification_authority)
        if authority_selection is not None:
            authority_bundle = _bind_verification_authority(cfg, authority_selection[0], requirement_goal or "", os.getcwd(),
                                                            contract_artifact, expected_sha256=authority_selection[1],
                                                            clarifications=clarification_texts)
    except AuthorityBundleError as e:
        click.secho(f"[Verification authority refused] {e}", bold=True, fg="red")
        output.fail_with(e)
        sys.exit(1)
    if authority_bundle is not None:
        click.secho(f"Verification authority bound: {authority_bundle.authority_id} sha256 {authority_bundle.digest[:12]} "
                    f"(covers {', '.join(f'{rid}:{c.claim}' for rid in sorted(authority_bundle.covers) for c in authority_bundle.covers[rid])}; "
                    "operator sufficiency, not a proof; runs "
                    "under containment only)", dim=True, err=True)

    dispositions = None
    if requirement_disposition:
        from kriya.workflow.requirement_disposition import RequirementDispositionError
        try:
            dispositions = _bind_requirement_disposition(cfg, requirement_disposition, requirement_goal or "",
                                                         os.getcwd(), contract_artifact, clarification_texts)
        except RequirementDispositionError as e:
            click.secho(f"[Requirement disposition refused] {e}", bold=True, fg="red")
            output.fail_with(e)
            sys.exit(1)
        listed = ", ".join(f"{rid}" + ("" if e.claim is None else f":{e.claim}") + f"={e.disposition}"
                           for rid in sorted(dispositions.entries) for e in dispositions.entries[rid])
        click.secho(f"Requirement disposition bound: {dispositions.source_name} sha256 {dispositions.digest[:12]} "
                    f"({listed}; operator {dispositions.operator['identity']}; reported, never satisfied)", dim=True, err=True)

    from kriya.application import RunArtifacts, RunService, RunServiceDeps
    from kriya.context import RequestContext

    composed = RunService().start(RequestContext.local(os.getcwd()), cfg,
                                  RunArtifacts(acceptance=acceptance_artifact, acceptance_approval=approval_artifact, requirement_contract=contract_artifact,
                                               requirement_dispositions=dispositions, verification_authority_bundle=authority_bundle),
                                  RunServiceDeps(LLMClient=LLMClient, Kernel=Kernel, WorkflowEngine=WorkflowEngine))  # the patched names, looked up now
    llm, kernel, we = composed.llm, composed.kernel, composed.engine
    if clarifications is not None:
        we.goal_clarifications = clarifications   # GOAL-CLARIFICATION-001: every requirement_set_for of the run derives REQ-C from these answers
    if approval_artifact is not None:
        click.secho(f"Acceptance approval bound: {approval_artifact.source_name} sha256 {approval_artifact.digest[:12]} "
                    f"(human acceptance authority for {', '.join(sorted(approval_artifact.entries))}; not a proof)",
                    dim=True, err=True)
    
    current_step = None

    def on_stream(step_name: str, token: str):
        nonlocal current_step
        if current_step != step_name:
            current_step = step_name
            # No separate ">>> Step: X <<<" announcement here anymore - it
            # duplicated the solid-line phase banner run_generation_workflow()
            # itself now logs (kriya/workflow/workflow.py::_log_phase_banner,
            # visible on this same console via the root logger's stderr
            # handler) for the exact same transition, confirmed live to print
            # seconds apart for the identical phase. This callback still owns
            # the one thing the banner doesn't: streaming the raw token output.
            if step_name == "Review":
                click.echo("Preparing reviewer report...")
        # The complete Reviewer artifact has one terminal owner: the approval
        # context when approval is required, otherwise the final report block.
        # Token streaming it as well would display the same report twice.
        if step_name == "Review":
            return
        click.echo(token, nl=False)
        sys.stdout.flush()

    def on_change_approval(files: List[Dict[str, str]], reason: str) -> Any:
        return _approval_decision(files, reason, yes)

    on_approval = TypedApprovalCallback(on_change_approval, lambda subject: _runtime_command_decision(subject, yes),
                                        lambda subject: _verifier_repair_decision(subject, yes),
                                        lambda subject: _verifier_semantic_decision(subject, yes),
                                        # PLAN-REVIEW-001: only a desktop launch (already open here) has a person to confirm the plan; CLI/CI runs get no port
                                        _plan_review_decision if _launch_is_active() else None)

    def on_skill_gap(reason: str, skill_names: List[str]) -> Optional[str]:
        from kriya.control.launch import (
            decline_decision,  # GUI M7: a desktop launch declines (and records) what the run can proceed without
        )
        if decline_decision("skill_gap_decision", reason, {"skills": [str(n) for n in skill_names][:20]}):
            return None
        if yes:
            click.secho(f"\n[Auto-Skipping Skill Gap Check] {reason}", dim=True)
            return None

        click.secho(f"\n[Skill Gap Detected] {reason}", bold=True, fg="yellow")
        supplied = click.prompt(
            "Provide a URL, file path, or paste reference text to strengthen it "
            "(leave blank to proceed anyway with best-effort generation)",
            default="", show_default=False
        )
        return supplied.strip() or None

    def on_skill_conflict(skill_a: str, rule_a: str, skill_b: str, rule_b: str, explanation: str) -> Optional[str]:
        from kriya.control.launch import decline_decision
        if decline_decision("skill_conflict_decision", explanation or "two active skills may conflict", {"skills": [skill_a, skill_b]}):
            return None
        if yes:
            click.secho(f"\n[Auto-Skipping Skill Conflict Check] '{skill_a}' vs '{skill_b}'", dim=True)
            return None

        click.secho(f"\n[Possible Skill Conflict] '{skill_a}' and '{skill_b}' are both active for this run:", bold=True, fg="yellow")
        click.echo(f"  [{skill_a}] {rule_a}")
        click.echo(f"  [{skill_b}] {rule_b}")
        if explanation:
            click.echo(f"  Why: {explanation}")
        choice = click.prompt(
            "Which rule should govern this generation? "
            "(a = prefer skill A's rule, b = prefer skill B's rule, both = not actually conflicting)",
            type=click.Choice(["a", "b", "both"]), default="both"
        )
        click.secho("This decision will be remembered for future runs of these two skills.", dim=True)
        return {"a": "prefer_a", "b": "prefer_b", "both": "both_ok"}[choice]

    def on_web_lookup(found: List[Dict[str, str]]) -> bool:
        from kriya.control.launch import decline_decision
        if decline_decision("web_lookup_review", f"{len(found)} live-lookup reference(s) need a decision", {"terms": [str(i.get("term")) for i in found][:20]}):
            return False
        if yes:
            click.secho(f"\n[Auto-Skipping Live Lookup Review] found {len(found)} reference(s), discarding under -y", dim=True)
            return False

        click.secho(f"\n[Live Lookup] Found {len(found)} reference(s) to strengthen skill coverage for this run:", bold=True, fg="yellow")
        for item in found:
            click.echo(f"  [{item['term']}] {item['url']}")
            if item.get("snippet"):
                click.echo(f"    {item['snippet'][:160]}")
        return click.confirm("\nUse these references for this run? (declining discards all of them, none partially)")

    def on_web_lookup_query(terms: List[str], base_url: str) -> bool:
        from kriya.control.launch import decline_decision
        if decline_decision("web_lookup_query", "Kriya wants to send a live-lookup search", {"terms": [str(t) for t in terms][:20]}):
            return False
        # Only ever called when autonomy.web_lookup_auto_approve is False -
        # WorkflowEngine._approve_web_lookup() short-circuits to True without
        # reaching this callback at all when that opt-in is set.
        if yes:
            click.secho(
                f"\n[Auto-Skipping Live Lookup] would search for {terms} via {redact_text(base_url)} - skipped under "
                "-y (set autonomy.web_lookup_auto_approve: true to allow this unattended)",
                dim=True
            )
            return False

        click.secho("\n[Live Lookup] Kriya wants to search for reference material on:", bold=True, fg="yellow")
        for t in terms:
            click.echo(f"  - {t}")
        click.echo(f"via: {redact_text(base_url)}")
        return click.confirm(
            "\nSend this search? (only these bare technology-name terms are sent - "
            "never goal/design/code/error text)"
        )

    if from_milestones:
        # Mirrors on_approval's exact shape (present callback -> ask; -y ->
        # safe default) - only "abandon"/"retry" are offered, never a silent
        # skip-ahead, since a later milestone building on a known-broken one
        # directly contradicts the vertical-slice premise this whole feature
        # relies on (see kriya/workflow/milestones.py's run_milestones()).
        def on_milestone_failure(failed_index: int, total: int, milestone, failure_result: Dict[str, Any]) -> str:
            if yes:
                click.secho(f"\n[Milestone {failed_index}/{total} FAILED] Auto-abandoning under -y", fg="red")
                return "abandon"
            click.secho(f"\n[Milestone {failed_index}/{total} FAILED]", bold=True, fg="red")
            click.echo(f"  Goal: {milestone.goal}")
            click.echo(f"  Status: {failure_result.get('status')}")
            # A knowledge_gap-shaped failure is not an ordinary quality-gate
            # failure - "retry" re-issues the IDENTICAL goal, so without the
            # knowledge risk having been confirmed for this whole run (--yes
            # or --knowledge-policy permissive), it reproduces the exact same
            # knowledge_gap every time rather than ever making progress.
            if failure_result.get("status") == "knowledge_gap":
                click.secho(
                    "  This is a knowledge-gap pause, not a quality-gate failure - "
                    "retrying will reproduce the identical gap. Re-run with -y or "
                    "--knowledge-policy permissive to accept the risk for this whole "
                    "milestone sequence, then resume with the same "
                    "`generate --from-milestones` command.",
                    fg="yellow",
                )
            return click.prompt(
                "What do you want to do? (abandon = stop here, keeping whatever earlier "
                "milestones already applied; retry = try this milestone again from scratch)",
                type=click.Choice(["abandon", "retry"]), default="abandon"
            )

        async def run_milestone_sequence():
            from kriya.workflow.milestones import load_or_resume_milestone_run_state
            with open(from_milestones, "r", encoding="utf-8") as fh:
                plan_data = json.load(fh)
            workspace_path = os.getcwd()
            # milestones/original_goal always come from THIS load of the plan
            # file (so a hand-edit made between runs takes effect); progress
            # (completed_milestone_ids/established_dependencies/
            # verification_commands) resumes from an existing same-group_id
            # sidecar if a prior invocation of this plan got partway through -
            # see load_or_resume_milestone_run_state's own docstring.
            run_state = load_or_resume_milestone_run_state(workspace_path, plan_data)
            # Learned knowledge for the plan's own user goal (never a
            # milestone's MilestonePlanner text), fenced in every unit.
            reference_context = await _learned_reference_context(cfg, run_state.original_goal)
            await kernel.start()
            # MA7-C4: routes through WorkflowController when
            # workflow_controller.enabled (same gate/shape as plain
            # generate's own _dispatch_generation) - pure passthrough to
            # run_milestones() with the packaged default.
            result = await _dispatch_milestones(
                we, cfg, run_state, workspace_path,
                approval_callback=on_approval,
                stream_callback=on_stream,
                skill_gap_callback=on_skill_gap,
                skill_conflict_callback=on_skill_conflict,
                web_lookup_callback=on_web_lookup,
                web_lookup_query_callback=on_web_lookup_query,
                milestone_failure_callback=on_milestone_failure,
                # Decided once, up front, for the whole sequence - unlike plain
                # `generate`'s per-gap interactive resolution, a milestone
                # sequence has no equivalent mid-run gap-detail UI (see
                # run_milestones()'s own docstring). Mirrors plain generate's
                # "-y or permissive policy already means accept this risk"
                # convention rather than introducing new milestone-specific
                # flags.
                knowledge_risk_confirmed=yes or knowledge_policy == 'permissive',
                resume=resume,
                resume_id=resume_id,
                reference_context=reference_context,
            )
            await kernel.stop()
            return result

        try:
            with begin_mutating_run(os.getcwd()):
                milestone_result = asyncio.run(_closing(llm, run_milestone_sequence()))
        except UncertainWorkspaceStateError as e:
            click.secho(f"\n[Recovery Required] {e}", bold=True, fg="red")
            output.fail_with(e)
            sys.exit(1)
        except WorkspaceLockHeldError as e:
            click.secho(f"\n[Workspace Locked] {e}", bold=True, fg="red")
            output.fail_with(e)
            sys.exit(1)
        except Exception as e:
            output.fail_with(e)
            click.secho(f"Milestone sequence error: {output.failure_line()}", fg="red")
            sys.exit(1)

        output.result = milestone_result
        if not json_output:
            status = milestone_result.get("status")
            click.secho(
                f"\n=== Milestone sequence: {status} ===", bold=True,
                fg="green" if status == "success" else "red"
            )
            committed_units = milestone_result.get("committed_work_units")
            if status != "success" and committed_units:
                # Units commit incrementally; the plan failing later does not
                # undo them. Built from the result only: a unit can fail after
                # its own commit (a dropped dependency, the artifact registry).
                failed_unit = milestone_result.get("milestone_id") or (
                    "integration" if status == "integration_failed" else None)
                note = "Committed and still applied (not rolled back): " + ", ".join(committed_units) + "."
                if failed_unit in committed_units:
                    note += f" {failed_unit} failed after its changes were committed; they remain applied."
                elif failed_unit:
                    note += f" {failed_unit} failed before its changes were applied."
                click.secho(note + " The plan is not successful.", fg="yellow")
            click.echo(json.dumps(milestone_result, indent=2, default=str))
        if milestone_result.get("status") == "applied_requirements_open" and not json_output:
            for line in applied_requirements_open_lines(milestone_result):
                click.secho(line, fg="yellow")
        sys.exit(result_exit_code(milestone_result))  # S6: the one exit table (cli_output.result_exit_code)

    async def run_workflow():
        # AUTH-GOAL-CONTAMINATION-001: `goal` stays the user's exact words;
        # retrieved text travels separately and is fenced as untrusted.
        reference_context = await _learned_reference_context(cfg, goal)
        memory_text, memory_ids = _project_memory_context(os.getcwd())
        run_started_at = datetime.now(timezone.utc).isoformat()
        reference_context = memory_text + reference_context if memory_text else reference_context

        await kernel.start()
        res = await _dispatch_generation(
            we, cfg,
            goal=goal,
            workspace_path=os.getcwd(),
            approval_callback=on_approval,
            stream_callback=on_stream,
            skill_gap_callback=on_skill_gap,
            skill_conflict_callback=on_skill_conflict,
            web_lookup_callback=on_web_lookup,
            web_lookup_query_callback=on_web_lookup_query,
            resume=resume,
            resume_id=resume_id,
            protected_source_file=file,
            reference_context=reference_context,
            **mr_options,
        )

        if isinstance(res, dict) and res.get("status") == "knowledge_gap":
            gap_report_dict = res["gap_report"]
            unacked_gaps = []
            for g in gap_report_dict.get("gaps", []):
                coord = g["library"]
                if coord not in ack_knowledge_gap:
                    unacked_gaps.append(g)

            if not unacked_gaps or knowledge_policy == 'permissive':
                _mark_run_in_progress(cfg, res.get("run_id"), goal)
                res = await _dispatch_generation(
                    we, cfg,
                    goal=goal,
                    workspace_path=os.getcwd(),
                    approval_callback=on_approval,
                    stream_callback=on_stream,
                    skill_gap_callback=on_skill_gap,
                    skill_conflict_callback=on_skill_conflict,
                    web_lookup_callback=on_web_lookup,
                    web_lookup_query_callback=on_web_lookup_query,
                    knowledge_risk_confirmed=True,
                    resume=resume,
                    resume_id=resume_id,
                    # Reuse the just-returned run_id so this retry's own eventual
                    # trace row supersedes (via traces.db's INSERT OR REPLACE on
                    # run_id, its primary key) the transient knowledge_gap row just
                    # written above, instead of leaving two independent rows behind.
                    trace_id_override=res.get("run_id"),
                    protected_source_file=file,
                    reference_context=reference_context,
                    **mr_options,
                )
            elif knowledge_policy == 'strict':
                click.secho("\n[KRIYA BLOCKED] Knowledge gap detected in strict mode:", bold=True, fg="red")
                for g in unacked_gaps:
                    version_desc = "no specific version mentioned" if g['version'] == "unspecified" else f"version {g['version']}"
                    click.secho(f"  - {g['library']} ({version_desc}): {g['reason']}", fg="red")
                await kernel.stop()
                output.result = dict(res, quality_gates_passed=False)
                sys.exit(1)
            else:  # 'warn'
                click.secho("\n⚠️  KNOWLEDGE GUARD RISK DETECTED", bold=True, fg="yellow")
                for g in unacked_gaps:
                    if g['version'] == "unspecified":
                        click.secho(f"  Library  : {g['library']} (no specific version mentioned)", fg="yellow")
                        click.secho(f"  Risk Level: {g['risk_level']}", fg="yellow")
                    else:
                        date_str = g["release_date"][:10] if g["release_date"] else "Unknown"
                        click.secho(f"  Library  : {g['library']} (version {g['version']})", fg="yellow")
                        click.secho(f"  Released : {date_str}  |  Risk Level: {g['risk_level']}", fg="yellow")
                    click.secho(f"  Reason   : {g['reason']}", fg="yellow")
                    click.echo("")

                if yes:
                    click.secho("[Auto-Confirming knowledge risk]", fg="green")
                    confirm = True
                else:
                    confirm = click.confirm("Do you want to proceed anyway despite the knowledge risk?")

                if confirm:
                    _mark_run_in_progress(cfg, res.get("run_id"), goal)
                    res = await _dispatch_generation(
                        we, cfg,
                        goal=goal,
                        workspace_path=os.getcwd(),
                        approval_callback=on_approval,
                        stream_callback=on_stream,
                        skill_gap_callback=on_skill_gap,
                        skill_conflict_callback=on_skill_conflict,
                        web_lookup_callback=on_web_lookup,
                        web_lookup_query_callback=on_web_lookup_query,
                        knowledge_risk_confirmed=True,
                        resume=resume,
                        resume_id=resume_id,
                        # Same reasoning as the permissive/acked retry above - reuse
                        # the just-returned run_id so this retry's own trace row
                        # supersedes the transient knowledge_gap one instead of
                        # leaving two independent rows behind.
                        trace_id_override=res.get("run_id"),
                        protected_source_file=file,
                        reference_context=reference_context,
                        **mr_options,
                    )
                else:
                    if click.confirm("Would you like Kriya to scaffold skill templates for these libraries?"):
                        from kriya.tools.knowledge import KnowledgeGuard
                        knowledge_config = cfg.knowledge
                        cutoff = cfg.llm.knowledge_cutoff
                        if knowledge_config.training_cutoff != "2023-12-01":
                            cutoff = knowledge_config.training_cutoff
                        guard = KnowledgeGuard(
                            skills_dir=cfg.paths.skills,
                            cutoff_date_str=cutoff,
                            offline=knowledge_config.offline_mode
                        )
                        operator_engine = SkillEngine.from_config(cfg, operator=True)      # the person confirmed the scaffold above
                        for g in unacked_gaps:
                            t_dir = guard.generate_skill_template(g["library"], g["version"], engine=operator_engine)
                            click.secho(f"Created skill template at: {t_dir}", fg="green")
                        click.secho("\n💡 INFO: Please populate the scaffolded files with specific API rules or version matching logic.", fg="cyan")
                        click.secho("  - Update skill.yaml to set tags and version range support (e.g. 'supported_versions: >=2.18.0').", fg="cyan")
                        click.secho("  - Add coding rules to rules.txt to direct model behavior.", fg="cyan")
                        click.secho("  - Add detailed code blocks to instructions.md and files in examples/.", fg="cyan")
                        click.secho("Refer to Part 2 Section 2-D of the User Guide for detailed instructions.", fg="cyan")
                    await kernel.stop()
                    # Declining a required knowledge/safety decision is an
                    # unsuccessful generation, not a successful no-op. Keep it
                    # non-zero for CI and shell callers.
                    output.result = dict(res, quality_gates_passed=False)
                    sys.exit(3)

        await kernel.stop()
        _remember_project(os.getcwd(), res, memory_ids, run_started_at)

        click.secho("\n=== Generation Workflow Completed ===", bold=True)
        if res.get("toolchain_warning"):
            # Shown regardless of pass/fail - a version mismatch that didn't bite
            # THIS goal may still bite on a different machine or a later,
            # JVM-flag-sensitive one.
            click.secho(f"[TOOLCHAIN PREFLIGHT WARNING] {res['toolchain_warning']}", fg="yellow")
        if res.get("lsp_warning"):
            # Same reasoning as toolchain_warning above - a run that silently
            # got no LSP grounding when it should have is worth knowing about
            # regardless of whether the run otherwise passed.
            click.secho(f"[LSP WARNING] {res['lsp_warning']}", fg="yellow")
        if res.get("unresolved_skill_gaps"):
            # Shown regardless of pass/fail - a shaky success is exactly the case
            # this matters most for: nothing else would ever tell you the result
            # rests on a technology Kriya has no verified information for.
            click.secho(
                "[UNVERIFIED KNOWLEDGE] Generation proceeded without verified information for: "
                f"{', '.join(res['unresolved_skill_gaps'])}. Consider `kriya skills show <name>` "
                "or supplying reference material via a future run.",
                fg="yellow",
            )
        if res.get("skill_staleness_warnings"):
            # A skill CAN be verified and still be stale - verified_context
            # records what version it was actually proven against, and a
            # later goal naming a different version of the same library is
            # exactly the case a passing Runtime Verification run gives no
            # signal about on its own.
            for warning in res["skill_staleness_warnings"]:
                click.secho(f"[SKILL STALENESS] {warning}", fg="yellow")
        if res.get("status") == "needs_review":
            _echo_needs_review(res)
        elif res.get("failure_type") in ("GOAL_CLARIFICATION_REQUIRED", "GOAL_CLARIFICATION_ROUND_LIMIT"):
            _echo_goal_clarification(res)
        elif res.get("status") == "applied_requirements_open":
            # S6 (C-02): the change is applied and its requirement truth is not resolved - never "PASSED", never "not applied".
            for line in applied_requirements_open_lines(res):
                click.secho(line, bold=line.startswith("Result:"), fg="red" if line.startswith("Result:") else "yellow")
        elif res.get("files") and res.get("final_review_refusal"):
            _echo_final_review_refusal(res)
        elif res.get("files"):
            status_color = "green" if res.get('quality_gates_passed') else "red"
            status_text = "PASSED" if res.get('quality_gates_passed') else "FAILED"
            click.secho(f"Quality Gates: {status_text}", bold=True, fg=status_color)
            if res.get('quality_gates_passed'):
                click.echo(f"Files written to workspace: {', '.join(_delivered(res))}")
            else:
                click.secho(
                    f"Files attempted but NOT applied to workspace (quality gates failed): {', '.join(res['files'])}",
                    fg="red"
                )
                if res.get("failure_category"):
                    click.echo(f"Failure category: {res['failure_category']}")
                _print_terminal_diagnostics(res)
                # PRV-17 preflight correction (2026-09-03): an unauthorized/
                # unrecoverable generation target reuses environment_failure
                # purely as its STOP mechanism (see retry_strategy.py's own
                # comment) but is a plan/scope defect, not a machine/toolchain
                # problem - failure_category already distinguishes the two
                # (set in kriya/workflow/workflow.py), so this toolchain-
                # specific message and its "check your Java/Maven toolchain"
                # advice must not fire for it.
                if res.get("environment_failure") and res.get("failure_category") not in (
                    "unauthorized_generation_target", "candidate_independent_deterministic_failure",
                    "generation_budget_exhausted", "work_ceiling_exhausted", "containment_setup_failed", "regression_unattributed",
                    "fallback_model_incompatible", "model_candidate_unavailable", "context_edit_protocol_unsatisfiable",
                "provider_contract_violation",
                    "requirements_unresolved", "contract_registry_blocked", "goal_insufficient_for_verification",
                    "verification_authority_required", "verification_authority_unavailable",
                    "static_analysis_blocked", "static_analysis_unknown", "static_analysis_unavailable",
                    "workspace_commit_failed", "verifier_semantic_authority_required",
                ):
                    click.secho(
                        f"\n[ENVIRONMENT/TOOLCHAIN ISSUE] {_stop_reason(res)}\n"
                        "Kriya stopped retrying early rather than burning its retry budget "
                        "re-generating code that could never fix this - run `kriya doctor` "
                        "to check your language toolchain resolution.",
                        fg="yellow", bold=True
                    )
                # VAL-001 G1-DEVINV2 (2026-09-20): a full-regression block
                # with no candidate-attributable evidence is neither an
                # environment/toolchain problem nor an ordinary retryable
                # code defect - see kriya/workflow/workflow.py's own
                # _full_regression_unattributed branch.
                if res.get("failure_category") == "regression_unattributed":
                    click.secho(
                        f"\n[REGRESSION UNATTRIBUTED] {_stop_reason(res)}\n"
                        "Kriya stopped retrying early: the full-regression suite's aggregate "
                        "outcome changed relative to the captured PRE-mutation baseline, but "
                        "no specific test could be confirmed as caused by this candidate - "
                        "every per-test failure either matches the baseline exactly, or was "
                        "independently replayed (in isolation, against both a pristine and a "
                        "candidate copy) and could not be confirmed either way - an "
                        "indeterminate/non-reproducible result is never treated as a known "
                        "pre-existing failure, only as unattributable. "
                        "Investigate the full-regression output directly; further Developer "
                        "regeneration cannot resolve this.",
                        fg="yellow", bold=True
                    )
                # PRV-17 (2026-09-08, P7 efficiency finding): a candidate-
                # independent deterministic failure (kriya/workflow/
                # deterministic_failure_diagnostic.py) is neither an
                # environment/toolchain problem nor a plan/scope defect - an
                # isolated baseline replay already proved no candidate change
                # could have resolved it, so the advice must point at the
                # validator/build configuration, not the toolchain.
                if res.get("failure_category") == "candidate_independent_deterministic_failure":
                    click.secho(
                        f"\n[DETERMINISTIC VALIDATOR DEFECT] {_stop_reason(res)}\n"
                        "Kriya stopped retrying early: replaying the same deterministic check "
                        "against an isolated copy of the pre-candidate baseline reproduced the "
                        "identical failure, proving no further Developer regeneration could "
                        "have fixed it - the defect is in the validator or build configuration "
                        "itself, not the generated code.",
                        fg="yellow", bold=True
                    )
                # Demo-01 Finding 4 (2026-09-11): GENERATION TIME BUDGET
                # EXHAUSTED was previously funneled into the same
                # state.environment_failure field the genuine toolchain
                # cases above use (retry_strategy.py reuses that field/the
                # STOP_ENVIRONMENT mechanism deliberately for any stop
                # reason no further retry can fix), so it inherited the
                # SAME "[ENVIRONMENT/TOOLCHAIN ISSUE]"/`kriya doctor`
                # message even though running `kriya doctor` cannot help a
                # run that simply ran out of configured time - a terminal
                # STOP CONDITION, not a root ENVIRONMENT/TOOLCHAIN failure.
                # This is a distinct, dedicated message, not toolchain
                # advice repurposed.
                if res.get("failure_category") == "no_progress":
                    click.secho(no_progress_stop_message(res.get("retry_progress")), fg="yellow")
                if res.get("failure_category") == "generation_budget_exhausted":
                    click.secho(
                        f"\n[GENERATION BUDGET EXHAUSTED] {_stop_reason(res)}\n"
                        "Kriya stopped retrying because the configured generation time budget "
                        "ran out before another repair attempt could safely begin - this is a "
                        "terminal stop condition, not an environment/toolchain problem; running "
                        "`kriya doctor` will not help. Increase autonomy."
                        "generation_time_budget_seconds if this goal genuinely needs more time, "
                        "or reduce the plan's file scope. Any earlier, still-unresolved "
                        "engineering failure from a prior attempt (if one occurred) remains in "
                        "this run's own persisted gate_outcomes/trace record, distinct from this "
                        "stop reason.",
                        fg="yellow", bold=True
                    )
                # SEC-001 (2026-09-11): a required containment backend was
                # unavailable/misconfigured/failed to prepare - Kriya
                # refused to run the command uncontained rather than
                # silently degrading. Not an environment/toolchain problem
                # `kriya doctor` can diagnose, and not something further
                # Developer retries can fix.
                # PRD-017: the configured fallback model cannot serve the
                # attempt it was chosen for (kriya/workflow/model_transition.py).
                # PRD-020: an original requirement has no accepted evidence
                # and the requirement policy blocks success.
                # PRD-031A: the static-analysis gate stopped the run; nothing was applied.
                if str(res.get("failure_category") or "").startswith("static_analysis_"):
                    click.secho(
                        f"\n[STATIC ANALYSIS] {_stop_reason(res)}\n"
                        "Nothing was applied. See the static-analysis evidence file for every finding; "
                        "only an operator waiver (`kriya static-analysis waive`) can accept a blocking "
                        "finding, and coverage gaps or scanner failures are never waivable.",
                        fg="yellow", bold=True
                    )
                _echo_admission_refusal(res)
                if res.get("failure_category") == "requirements_unresolved":
                    click.secho(
                        f"\n[REQUIREMENTS UNRESOLVED] {_stop_reason(res)}\n"
                        "Nothing was applied. The verifier gave no accepted evidence for these "
                        "requirements of your goal; restate them concretely, or review the result "
                        "(autonomy.requirement_unknown_policy / requirement_unverified_policy).",
                        fg="yellow", bold=True
                    )
                if res.get("failure_category") == "context_edit_protocol_unsatisfiable":
                    click.secho(
                        f"\n[NO FEASIBLE EDIT OPERATION] {_stop_reason(res)}\n"
                        "Kriya stopped before asking the model for an edit it could not authorize: "
                        "the target's exact source for the change could not be localized or did not "
                        "fit, and its complete source was not available.",
                        fg="yellow", bold=True
                    )
                if res.get("failure_category") == "fallback_model_incompatible":
                    click.secho(
                        f"\n[FALLBACK MODEL INCOMPATIBLE] {_stop_reason(res)}\n"
                        "Kriya stopped instead of sending this attempt to a fallback model that "
                        "cannot do what it requires. Fix the llm_chain entry (its capabilities, "
                        "or re-run `kriya model qualify` for it), or remove it from llm_chain.",
                        fg="yellow", bold=True
                    )
                _print_workspace_commit_failure(res)
                if res.get("failure_category") == "containment_setup_failed":
                    click.secho(
                        f"\n[CONTAINMENT SETUP FAILED] {_stop_reason(res)}\n"
                        "Kriya stopped retrying because a required execution-containment "
                        "backend could not be established for a command that needed one - "
                        "this is a configuration/environment problem with the containment "
                        "backend itself (not the generated code), and `kriya doctor` will not "
                        "help. Check autonomy.containment_backend and the backend's own "
                        "availability.",
                        fg="yellow", bold=True
                    )
                if res.get("run_id"):
                    click.secho(
                        f"Checkpoint saved - re-run with the same goal and add "
                        f"--resume-id {res['run_id']} (or just --resume) to retry Developer generation "
                        "without redoing Plan/Design.",
                        fg="yellow"
                    )
            if res.get("review") and not res.get("review_included_in_approval"):
                # Demo-01 Run A finding (2026-09-11): this used to print the
                # same "Reviewer Report & Run Instructions" header regardless
                # of quality_gates_passed - a rejected, unapplied candidate's
                # review (already told not to include run instructions, see
                # ReviewerAgent.rejected_candidate_system_prompt) still needs
                # its own header, so the diagnostic-only nature is visually
                # unambiguous even if the model imperfectly complies.
                _print_static_analysis_banner(res)
                if res.get("quality_gates_passed"):
                    click.secho("\n=== Reviewer Report & Run Instructions ===", bold=True, fg="cyan")
                else:
                    click.secho(
                        "\n=== Rejected Candidate Review (diagnostic only - NOT applied to workspace) ===",
                        bold=True, fg="red",
                    )
                click.echo(res.get("review"))
        elif res.get("no_mutation_required"):
            # VERIFICATION-CONTRACT-003: the baseline already satisfied every mandatory requirement under the
            # sealed verification authorities - a legitimate success, no model was called, nothing changed.
            outcomes = (res.get("requirements") or {}).get("outcomes") or {}
            click.secho(
                "\n[NO MUTATION REQUIRED] The baseline already satisfies every mandatory requirement of the goal "
                "under the sealed verification authorities; no model was called and no file changed. "
                + ("Requirement outcomes: " + ", ".join(f"{rid}={outcome}" for rid, outcome in sorted(outcomes.items()))
                   if outcomes else ""),
                fg="green", bold=True,
            )
        else:
            click.secho("No files written (either rejected or empty changes).", fg="yellow")
            _echo_admission_refusal(res)
            # Found live, 2026-08-25 (ignite_qpid_protocol, workflow_controller.enabled
            # enforce mode): when the very FIRST subtask of a structured plan fails,
            # `files` above stays empty (nothing was ever established) - the message
            # above alone left the user with zero indication of what actually went
            # wrong, unlike the legacy path's own detailed "Quality Gates: FAILED" +
            # failure_category + checkpoint-resume block a few lines up, which only
            # ever fires when `files` is non-empty. Reusing that same real per-
            # subtask detail (SubtaskResult.error, already computed and returned by
            # WorkflowController - see kriya/workflow/workflow_controller.py) rather
            # than leaving this branch a black box.
            for sr in res.get("subtask_results") or []:
                if sr.get("status") == "failed" and sr.get("error"):
                    click.secho(f"Subtask '{sr.get('subtask_id')}' failed: {sr['error']}", fg="red")
                    break

        # R1 Deliverable 5 (2026-09-08) - concise Performance summary from
        # the same generation_metrics dict already threaded into JSON output
        # and traces.db (see docs/assurance/KRIYA_PERFORMANCE_TELEMETRY.md).
        # High-value totals only - detailed per-call data belongs in the
        # structured artifact (traces.db/`kriya traces`), never flooded into
        # this terminal summary. Printed for the legacy/single-run path only
        # (the same scope generation_metrics itself is threaded through
        # here) - the milestone path has its own separate summary above.
        gm = res.get("generation_metrics") or {}
        # R1 Deliverable 5 correction (2026-09-08): plan_repair_attempts is a
        # sibling top-level key on `res`, not part of `gm` - it comes from
        # WorkflowController._run_structured_enforce's own repair_attempts
        # counter (kriya/workflow/workflow_controller.py), a structured-plan
        # concept that only exists when workflow_controller.enabled=True
        # (not the packaged default). Read unconditionally so it still shows
        # for an enforce-mode run even though enforce mode's own aggregated
        # result never populates generation_metrics (a separate, accepted
        # R1 limitation - see docs/assurance/KRIYA_PERFORMANCE_TELEMETRY.md).
        # None (the packaged-default legacy/single-run path has no repair-
        # round concept at all) is printed as "unavailable", never guessed.
        plan_repair_attempts = res.get("plan_repair_attempts")
        if gm or plan_repair_attempts is not None:
            llm = gm.get("llm") or {}
            validators = gm.get("validators") or {}
            retry = gm.get("retry") or {}

            def _fmt_duration(seconds: Optional[float]) -> str:
                if seconds is None:
                    return "n/a"
                minutes, secs = divmod(int(seconds), 60)
                return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"

            click.secho("\nPerformance", bold=True)
            click.echo("-----------")
            if gm:
                click.echo(f"Total wall:             {_fmt_duration(gm.get('total_wall_seconds'))}")
                click.echo(f"LLM calls:              {llm.get('calls', 0)}")
                click.echo(f"LLM wall:               {_fmt_duration(llm.get('wall_seconds'))}")
                click.echo(f"Validator wall:         {_fmt_duration(validators.get('wall_seconds'))}")
                click.echo(f"Developer attempts:     {llm.get('developer_calls', 0)}")
                # Was mislabeled "Planner repair rounds" prior to this
                # correction - full_set_attempts counts the Developer's own
                # full-file-set attempts (GenerationState.attempts_by_mode),
                # unrelated to structured-plan Planner repair.
                click.echo(f"Developer full-set retries: {retry.get('full_set_attempts', 0)}")
                click.echo(f"Baseline replays:       {retry.get('baseline_replay_count', 0)}")
            if plan_repair_attempts is not None:
                click.echo(f"Planner repair rounds:  {plan_repair_attempts}")
            else:
                click.echo("Planner repair rounds:  unavailable (structured-plan repair not active for this run)")
            # Categories above overlap by design (a validator call happens
            # WHILE wall-clock time toward total_wall also elapses) - never
            # presented as though they sum exactly to total wall.
            if gm:
                click.secho(
                    "(LLM/validator wall overlap with total wall - they are not additive)",
                    dim=True,
                )

        return res

    try:
        with begin_mutating_run(os.getcwd()):
            final_res = asyncio.run(_closing(llm, run_workflow()))
    except UncertainWorkspaceStateError as e:
        click.secho(f"\n[Recovery Required] {e}", bold=True, fg="red")
        output.fail_with(e)
        sys.exit(1)
    except WorkspaceLockHeldError as e:
        click.secho(f"\n[Workspace Locked] {e}", bold=True, fg="red")
        output.fail_with(e)
        sys.exit(1)
    except Exception as e:
        output.fail_with(e)
        click.secho(f"Workflow error: {output.failure_line()}", fg="red")
        # No generic "--resume" hint here: whether a resume is accepted is decided later by validate_resume_against_reality, with
        # state this handler does not have (a checkpoint can exist and still be rejected). The result path above prints the
        # hint only for a returned run id.
        sys.exit(1)

    output.result = final_res

    # Click otherwise returns zero merely because the command function reached
    # its end. Workflow outcome is the process contract for both human and JSON
    # presentation modes: only terminally verified generation is success.
    sys.exit(result_exit_code(final_res))  # S6: the one exit table (cli_output.result_exit_code)

@main.command(name="plan-milestones")
@click.argument('goal', required=False)
@click.option('--file', '-f', type=click.Path(exists=True), help="Path to a text/markdown file containing the goal/prompt.")
@click.option('--output', '-o', type=click.Path(), default=None, help="Where to write the proposed milestone plan (default: .kriya/milestones/<group_id>.plan.json).")
@click.pass_context
def plan_milestones_cmd(ctx: click.Context, goal: Optional[str], file: Optional[str], output: Optional[str]) -> None:
    """Decompose a large goal into small, independently verifiable milestones.

    Slices by BEHAVIOR, not by code structure - writes the proposed plan to a
    file for review and possible hand-editing; nothing is executed. Run
    `kriya generate --from-milestones <file>` to actually execute a
    (possibly edited) plan against your workspace. Deliberately a separate,
    no-side-effects step: the slicing quality is worth a human eyeballing
    before N real generate calls run against a real workspace.
    """
    if file:
        try:
            with open(file, "r", encoding="utf-8") as fh:
                goal = fh.read()
        except Exception as e:
            click.secho(f"Failed to read goal file: {e}", fg="red")
            sys.exit(1)
    elif not goal:
        if not sys.stdin.isatty():
            goal = sys.stdin.read()
        else:
            click.secho("Error: Missing argument 'GOAL' or '--file' option.", fg="red")
            sys.exit(1)

    cfg: AppConfig = _workflow_config(ctx.obj['config'])
    llm = LLMClient(cfg)
    kernel = Kernel(config=cfg)
    we = WorkflowEngine(kernel, llm)

    def on_stream(token: str):
        click.echo(token, nl=False)
        sys.stdout.flush()

    async def run_plan():
        from kriya.workflow.milestones import plan_milestones
        await kernel.start()
        result = await plan_milestones(
            we.milestone_planner, goal, os.getcwd(), stream_callback=on_stream, trace_db=trace_db_path(cfg),
        )
        await kernel.stop()
        return result

    try:
        run_state, err = asyncio.run(_closing(llm, run_plan()))
    except Exception as e:
        click.secho(f"Milestone planning error: {e}", fg="red")
        sys.exit(1)

    if err:
        click.secho(f"\nMilestone planning failed: {err}", fg="red")
        sys.exit(1)

    workspace_path = os.getcwd()
    plan_path = output or os.path.join(workspace_path, ".kriya", "milestones", f"{run_state.group_id}.plan.json")
    os.makedirs(os.path.dirname(plan_path) or ".", exist_ok=True)
    with open(plan_path, "w", encoding="utf-8") as fh:
        json.dump(run_state.to_dict(), fh, indent=2)

    click.secho(f"\n=== Proposed {len(run_state.milestones)} milestone(s) ===", bold=True, fg="green")
    for m in run_state.milestones:
        click.secho(f"\n{m.id}. {m.goal}", bold=True)
        for a in m.acceptance:
            click.echo(f"   Verification: {a.description}")
        if m.depends_on:
            click.echo(f"   Depends on: {', '.join(sorted(m.depends_on))}")
    click.secho(f"\nPlan written to: {plan_path}", fg="cyan")
    click.echo("Review (and hand-edit if needed), then run:")
    click.secho(f"  kriya generate --from-milestones {plan_path} -y", fg="yellow")

@main.command()
@click.argument('file_path', type=click.Path(exists=True))
@click.option('--propose', 'propose_finding_id', default=None, metavar='FINDING_ID',
              help="A2: after the review, build an advisory (not-yet-approved) proposed "
              "modification from finding FINDING_ID (e.g. F2) in THIS review's own output - "
              "invocation-local, single-Java-file repository-aware review path only. Never "
              "modifies files, never invokes generation - see the printed proposal's own "
              "Authority/Approval fields.")
@click.option('--save', 'save_proposal', is_flag=True, default=False,
              help="A3-P1: with --propose, also persist the proposal to .kriya/proposals/<id>.json "
              "as PENDING_APPROVAL (see `kriya proposal show/approve/reject`). Without --save, "
              "the proposal is printed only, exactly as before - nothing is written.")
@click.pass_context
def review(ctx: click.Context, file_path: str, propose_finding_id: Optional[str], save_proposal: bool) -> None:
    """Run code review agent on a file or a folder."""
    cfg: AppConfig = ctx.obj['config']

    llm = LLMClient(cfg)
    reviewer = ReviewerAgent("reviewer", llm, cfg.agent_llms.reviewer.llm, cfg.agent_llms.reviewer.llm_chain,
                             max_output_tokens=cfg.agent_llms.reviewer.max_output_tokens)

    REVIEW_EXTENSIONS = (".py", ".java", ".xml", ".rb")

    try:
        files_to_review = []
        truncated = False

        # Every click.secho below this point is progress/status narration, not
        # the review itself - kept on stderr (err=True) so only the reviewer's
        # actual streamed output lands on stdout, the same convention applied
        # to `prompt generate`/`analyze` for the identical reason: a real
        # shell pipe consuming this command's stdout (or a REPL-side "save
        # this review" redirect) shouldn't have to filter out narration mixed
        # into the same stream as the real content.
        if os.path.isdir(file_path):
            click.secho(f"Scanning directory: {file_path}", fg="cyan", err=True)
            # Try git status first. -z gives NUL-separated, unquoted paths - the
            # default porcelain format quotes paths containing spaces/special
            # characters (e.g. `M "path with spaces/file.py"`), which a naive
            # whitespace-split silently mangles.
            import subprocess

            from kriya.application import admit_repository_read
            from kriya.context import RequestContext
            # S19 P1b (owner decision A): `git status` can run a repository-defined content filter; the one authority
            # decides through the APPLICATION use case (a typed refusal ends the review before any git runs here).
            admit_repository_read(RequestContext.local(None, request_id="review"), file_path)
            res = subprocess.run(git_argv(["git", "status", "--porcelain", "-z"]), cwd=file_path, capture_output=True, text=True, env=git_environment(child_environment()))
            if res.returncode == 0 and res.stdout.strip("\x00"):
                entries = res.stdout.split("\x00")
                i = 0
                while i < len(entries):
                    entry = entries[i]
                    if not entry:
                        i += 1
                        continue
                    # Normal entry: "XY PATH" (2-char status, space, path) - fixed
                    # positions, not a whitespace split, so paths containing spaces
                    # are handled correctly. A rename/copy entry is "XY NEW_PATH",
                    # i.e. entry[3:] is ALREADY the current/destination path (the
                    # one that exists on disk and is worth reviewing) - confirmed
                    # directly against real git output, not assumed: `git status
                    # --porcelain -z` puts the new path first and follows it with
                    # a SEPARATE bare (no status prefix) entry holding the OLD
                    # path, the opposite of what seems intuitive. That old-path
                    # continuation entry must be consumed (to keep the NUL-split
                    # stream aligned for whatever comes next) but never used as
                    # the file to review - using it looks up a path that no
                    # longer exists, silently finding nothing and falling through
                    # to the fallback recursive scan instead.
                    status, filepath = entry[:2], entry[3:]
                    if status[0] in ("R", "C") and i + 1 < len(entries):
                        i += 1  # consume and discard the old-path continuation entry
                    full = os.path.join(file_path, filepath)
                    if os.path.isfile(full) and filepath.endswith(REVIEW_EXTENSIONS):
                        files_to_review.append((filepath, full))
                    i += 1

            # Fallback to scanning folder recursively if no modified files found
            if not files_to_review:
                ignore_dirs = {".git", ".venv", "venv", "node_modules", "__pycache__"}
                for rel, full in _ordered_review_files(file_path, REVIEW_EXTENSIONS, ignore_dirs):
                    files_to_review.append((rel, full))
                    if len(files_to_review) >= 10: # Cap at 10 files
                        truncated = True
                        break
                if truncated:
                    click.secho(
                        "Note: more than 10 reviewable files found - only the first 10 (in repository-relative "
                        "path order) are being reviewed. Re-run against a subdirectory for full coverage.",
                        fg="yellow", err=True,
                    )
        else:
            files_to_review.append((os.path.basename(file_path), os.path.abspath(file_path)))

        if not files_to_review:
            click.secho("No Python, Java, or XML source files found to review.", fg="yellow", err=True)
            return

        click.secho(f"Reviewing {len(files_to_review)} file(s)...", fg="cyan", err=True)
        from kriya.workflow.context_budget import review_requests

        # Budget-aware batching (kriya/workflow/review_context.py - shared with the
        # generation workflow's own Reviewer stage). Confirmed live as a real, severe
        # bug: with no size control at all, a file (or file set) exceeding the model's
        # context window got silently truncated from the FRONT by the backend, cutting
        # off every "=== File: ... ===" framing marker along with it - the model
        # received an unlabeled fragment of raw code with no indication it was even
        # being asked to review anything, produced a confused non-review response, and
        # Kriya still reported success (exit 0) with no warning at all.
        file_contents: List[Tuple[str, str]] = []
        for rel, full in files_to_review:
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    file_contents.append((rel, f.read()))
            except Exception as e:
                click.secho(f"Failed to read file {rel}: {e}", fg="yellow", err=True)

        # Stage 6 SME review, Finding 3 (2026-08-15): unlike the embedded pipeline's
        # Reviewer stage (workflow.py), which always prefixes "Goal: {goal}...", this
        # standalone command sent bare file blobs with no framing at all - a real
        # mismatch with ReviewerAgent's own system prompt, which is written assuming a
        # goal exists to calibrate its "don't reject for missing tests the goal never
        # asked for" leniency rule against, and assumes one coherent generated
        # application for its mandatory "How to Run" section. Standalone review has
        # neither (arbitrary pre-existing code, often just a git-modified subset of a
        # larger unrelated project) - telling the model that explicitly, rather than
        # leaving it to guess, is what actually closes the gap (not fabricating a fake
        # goal, which would just invite it to invent requirements the goal doesn't
        # state).
        review_context_header = (
            "No specific goal or task was provided for this review - this is a general "
            "code-quality review of existing/arbitrary code, not something generated for "
            "a stated task. Do not invent or assume requirements; review for correctness, "
            "clarity, and maintainability on the code's own terms, and do not reject "
            "solely for missing tests/docs the way you would for an unmet stated goal. "
            "If this file set is only a partial slice of a larger project (e.g. just the "
            "files git reports as modified), the 'How to Run the Application' section "
            "should describe how to run/verify what's shown here to the extent "
            "determinable from it, or say plainly if that can't be determined from a "
            "partial file set.\n\n"
        )

        # PROMPT-BUDGET-FIT-001B: each batch gets the room its request leaves
        # after the Reviewer system prompt and the review header, refitted
        # for each role candidate that is called (PROMPT-FIT-ROLE-CHAIN-001).
        batches, truncated_relpaths, _ = review_requests(
            cfg, reviewer, file_contents, reviewer.system_prompt, review_context_header,
        )
        for rel in truncated_relpaths:
            # Even this one file alone doesn't fit - keep as many whole chunks as fit
            # and say so explicitly, both to the model (so it knows it's working from a
            # partial view, not confidently reviewing what it thinks is the complete
            # file) and to the user.
            click.secho(
                f"Warning: '{rel}' is too large to review in full within the "
                f"configured context window - reviewing only the portion that fits.",
                fg="yellow", err=True,
            )

        # Repository-aware Java review contract (A1-P1/A1-E2): only for the narrow,
        # unambiguous case of reviewing exactly one .java file whose content fit
        # in a single batch (untruncated/unsplit) - a deterministic member
        # inventory and bounded repository context are assembled BEFORE the
        # model call (no model-directed reads/tools), each item given a
        # Kriya-generated evidence id (M#/R#), and the model's own structured
        # response is deterministically adjudicated against those ids before
        # any confidence label reaches the user (A1-E2 - Kriya, not the
        # Reviewer, is authoritative for final finding confidence). Every
        # other case (directories, non-Java files, multi-batch splits) is
        # completely unchanged from before - still the free-form path.
        structured_evidence = None
        if (
            len(files_to_review) == 1
            and len(batches) == 1
            # Its whole content (never the files-omitted note or a cut prefix).
            and not truncated_relpaths
            and files_to_review[0][0].endswith(".java")
        ):
            from kriya.analyzer.java_members import extract_java_members
            from kriya.workflow.review_context import (
                build_member_evidence_ids,
                build_relation_evidence_ids,
                build_review_repository_context,
                find_java_repo_root,
                format_member_evidence_registry,
                format_relation_evidence_registry,
            )

            target_rel, target_full = files_to_review[0]
            target_content = dict(file_contents)[target_rel]
            members = extract_java_members(target_content)
            repo_root = find_java_repo_root(target_full)
            target_relpath_in_root = os.path.relpath(target_full, repo_root)
            repo_ctx = build_review_repository_context(
                repo_root, target_relpath_in_root, target_content, members,
            )
            member_ids = build_member_evidence_ids(members)
            relation_ids = build_relation_evidence_ids(repo_ctx.related_files)
            evidence_prefix = format_member_evidence_registry(member_ids) + format_relation_evidence_registry(repo_ctx, relation_ids)
            structured_evidence = (member_ids, relation_ids, evidence_prefix, target_relpath_in_root, repo_root)

        if propose_finding_id and not structured_evidence:
            click.secho(
                "--propose is only supported for the single-Java-file repository-aware review "
                "path (exactly one .java file, whose content fits in a single batch).",
                fg="red", err=True,
            )
            sys.exit(1)

        def on_stream(token: str):
            click.echo(token, nl=False)
            sys.stdout.flush()

        async def run_review():
            if structured_evidence:
                from kriya.workflow.review_context import (
                    adjudicate_findings,
                    build_proposed_modification,
                    build_structured_review_report,
                    format_proposed_modification,
                    parse_structured_findings,
                )

                member_ids, relation_ids, evidence_prefix, target_relpath_in_root, repo_root = structured_evidence
                click.secho("\n=== Code Review Report ===", bold=True, fg="cyan", err=True)
                # The whole file, as the first candidate's batch carries it
                # (this path requires one untruncated batch, see above).
                target_batch = batches[0].first()[len(review_context_header):]
                prompt = "=== TARGET SOURCE ===\n" + target_batch + evidence_prefix + "\n=== REVIEW TASK ===\n" + review_context_header
                raw = await reviewer.run_structured_review(prompt)
                if "_error" in raw:
                    click.secho(f"Structured review failed: {raw['_error']}", fg="red", err=True)
                    sys.exit(1)
                report = build_structured_review_report(raw, member_ids, relation_ids)
                click.echo(report)

                if propose_finding_id:
                    # A2: same adjudicated findings this exact call already computed inside
                    # build_structured_review_report() above - recomputed here (cheap, pure,
                    # no second model call) since that function doesn't expose them. Never
                    # touches DeveloperAgent/AuthorizedFileWriter/the generation workflow -
                    # see review_context.py's own A2 section docstring for the zero-write
                    # invariant this whole path is built to preserve.
                    findings = parse_structured_findings(raw.get("findings"))
                    adjudicated = adjudicate_findings(findings, member_ids, relation_ids)
                    try:
                        proposal = build_proposed_modification(
                            propose_finding_id, adjudicated, member_ids, relation_ids, target_relpath_in_root,
                            workspace_root=repo_root,
                        )
                    except ValueError as e:
                        click.secho(f"\nCannot build proposal: {e}", fg="red", err=True)
                        sys.exit(1)
                    click.echo("\n" + format_proposed_modification(proposal))
                    if save_proposal:
                        from kriya.workflow.proposal_store import persist_proposal
                        try:
                            persisted = persist_proposal(proposal, repo_root)
                        except ValueError as e:
                            click.secho(f"\nCannot save proposal: {e}", fg="red", err=True)
                            sys.exit(1)
                        click.secho(
                            f"\nSaved: .kriya/proposals/{persisted.proposal_id}.json "
                            f"(state={persisted.approval_state}, digest={persisted.proposal_digest[:12]}...)",
                            fg="cyan",
                        )
                        click.echo(
                            f"Review it, then run `kriya proposal approve {persisted.proposal_id}` "
                            "to explicitly approve it (nothing is executed automatically)."
                        )
                return

            for i, batch_prompts in enumerate(batches, 1):
                label = "=== Code Review Report ===" if len(batches) == 1 else f"=== Code Review Report (batch {i}/{len(batches)}) ==="
                click.secho(f"\n{label}", bold=True, fg="cyan", err=True)
                await reviewer.run(batch_prompts.first(), stream_callback=on_stream, candidate_prompt=batch_prompts)
                click.echo()

        asyncio.run(run_review())
    except Exception as e:
        click.secho(f"Review failed: {e}", fg="red", err=True)
        sys.exit(1)

main.add_command(authority_group)


@main.group(name="mr")
def mr_group() -> None:
    """MR-2: the ONE human approval of a multi-repository change (kriya/config/mr_approval.py)."""


@mr_group.command(name="prepare")
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False))
def mr_prepare_cmd(manifest: str) -> None:
    """Prepare the multi-repository change in MANIFEST: upstream to READY_TO_APPLY, promote its exact candidate artifact, downstream to
    READY_TO_APPLY against it. Writes no repository source. Ends with the set to approve (`kriya mr approve`)."""
    from kriya.application.mr_coordinator import MRCoordinatorRefused, run_prepare

    try:
        state = run_prepare(manifest)
    except MRCoordinatorRefused as refusal:
        click.secho(f"Refused: {refusal}", fg="red", err=True)
        sys.exit(1)
    click.echo(json.dumps({"global_state": state["global_state"], "set_digest": state.get("set_digest"), "mr_id": state["mr_id"],
                           "repositories": {name: repo.get("member", {}).get("root") for name, repo in state["repositories"].items()}}, indent=2))


@mr_group.command(name="apply")
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False))
@click.option("--set-digest", "set_digest", required=True, help="The set digest `kriya mr approve` recorded.")
def mr_apply_cmd(manifest: str, set_digest: str) -> None:
    """Apply the approved set in MANIFEST's order through each repository's canonical writer; prints per-repository and global outcomes."""
    from kriya.application.mr_coordinator import MRCoordinatorRefused, run_apply

    try:
        state = run_apply(manifest, set_digest)
    except MRCoordinatorRefused as refusal:
        click.secho(f"Refused: {refusal}", fg="red", err=True)
        sys.exit(1)
    click.echo(json.dumps({"global_state": state["global_state"],
                           "repositories": {name: repo.get("state") for name, repo in state["repositories"].items()}}, indent=2))
    sys.exit(0 if state["global_state"] == "APPLIED" else 1)


@mr_group.command(name="status")
@click.argument("mr_id", required=False)
@click.option("--json", "json_output", is_flag=True, help="Print the backend projection as JSON (the KUP `mr.list` / `mr.status` data).")
def mr_status_cmd(mr_id: Optional[str], json_output: bool) -> None:
    """Show recorded multi-repository changes (no MR_ID: the list, most recent first) or one change: its global state, each repository's
    state and phase results in application order, the set approval as the approval store verifies it, and the next steps the coordinator
    allows. Read-only: it approves, applies and changes nothing (the same projection the desktop cockpit shows)."""
    # the same `mr` service KUP's mr.list / mr.status reach through the client
    from kriya.application import MultiRepositoryStatusService
    from kriya.application.mr_approval_service import MRApprovalRefused

    service = MultiRepositoryStatusService()
    try:
        data = service.status(None, mr_id) if mr_id else service.list(None)
    except MRApprovalRefused as refusal:
        click.secho(f"Refused: {refusal}", fg="red", err=True)
        sys.exit(2)
    if json_output:
        click.echo(json.dumps(data, indent=2, sort_keys=True))
        return
    if not mr_id:
        if not data["available"]:
            click.secho(f"The record of multi-repository changes cannot be read: {data['unavailable_reason']}", fg="red", err=True)
            sys.exit(1)
        if not data["items"]:
            click.echo("No multi-repository change is recorded (`kriya mr prepare <manifest>` starts one).")
            return
        for item in data["items"]:
            click.echo(f"{item['mr_id']}  {item['global_state']:<18} {' -> '.join(item['repositories'])}  {item['updated_at'] or ''}")
        if data["truncated"]:
            click.echo(f"(latest {len(data['items'])} of {data['total']})")
        return
    change = data["change"]
    if change is None:
        click.secho(f"No multi-repository change {mr_id} is recorded.", fg="yellow")
        sys.exit(1)
    approval = change["set_approval"]
    click.secho(f"Change {change['mr_id']}: {change['global_state']}", bold=True)
    click.echo(f"Set approval: {approval['status']}" + (f" ({approval['set_digest']})" if approval["set_digest"] else ""))
    if change["promotion"]:
        click.echo(f"Promoted upstream artifact: {change['promotion']['gav']}")
    for repo in change["repositories"]:
        phases = "  ".join(f"{name} {repo[name]['status']}" + (f" [{', '.join(repo[name]['reason_codes'])}]" if repo[name]["reason_codes"] else "")
                           for name in ("prepare", "preflight", "apply") if repo[name])
        click.echo(f"  {repo['order'] + 1}. {repo['name']:<20} {repo['state'] or 'unknown':<16} {phases}  ({len(repo['changed_files'])} file(s))")
    if change["actions"]:
        click.echo("Next steps:")
        for action in change["actions"]:
            click.echo(f"  - {action['label']}{' [needs a person' + chr(39) + 's approval]' if action['requires_approval'] else ''}"
                       + (f": {action['command']}" if action["command"] else ""))
    elif change["terminal"]:
        click.echo("Nothing further to do: this change has ended.")


@mr_group.command(name="approve")
@click.argument("repositories", nargs=-1, required=True, type=click.Path(exists=True, file_okay=False))
def mr_approve(repositories: Tuple[str, ...]) -> None:
    """Approve the COMPLETE ordered set of prepared repositories (application order = argument order). Interactive only: every change is
    shown, and the set is approved only after you type its digest prefix. Nothing is applied here."""
    from kriya.application.mr_approval_service import SetNotApprovable, approval_request, approve_confirmed_set

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        click.secho("Refused: `kriya mr approve` is interactive only (a person must see and confirm the complete set).", fg="red", err=True)
        sys.exit(2)
    try:
        request = approval_request(repositories)
    except SetNotApprovable as refusal:
        click.secho(f"Refused: {refusal}", fg="red", err=True)
        sys.exit(2)
    for position, (member, (root, diff)) in enumerate(zip(request.members, request.diffs, strict=True), 1):
        click.secho(f"\n[{position}/{len(request.members)}] {root}", bold=True)
        click.echo(f"  base {member['base_commit']}  subject {member['subject_digest']}  upstream artifacts {member['upstream_artifacts']}")
        click.echo(diff)
        for review_root, unit, review in request.reviews:
            if review_root == root:
                click.secho(f"  Advisory review recorded at prepare time for unit {unit} (historical; it is not re-run at apply):", italic=True)
                click.echo("    " + review.replace("\n", "\n    "))
    click.secho(f"\nSet digest: {request.set_digest}", bold=True)
    typed = click.prompt("Type the first 12 characters of the set digest to approve this complete set (anything else declines)",
                         default="", show_default=False)
    try:
        granted = approve_confirmed_set(request, typed)
    except SetNotApprovable as refusal:
        click.secho(f"Declined: {refusal}", fg="yellow")
        sys.exit(1)
    click.secho(f"Approved set {granted}. Nothing has been applied; the coordinator applies it in order.", fg="green")


main.add_command(runs_group)


@main.group(name="proposal")
def proposal_group() -> None:
    """A3-P1: inspect/approve/reject persisted advisory proposals
    (.kriya/proposals/, created via `kriya review <file> --propose <id> --save`).
    Read-only + explicit approval-state changes only - never invokes generation,
    never writes to the target repository, never applies any change."""
    pass

@proposal_group.command(name="show")
@click.argument('proposal_id')
@click.pass_context
def proposal_show(ctx: click.Context, proposal_id: str) -> None:
    """Display a persisted proposal's state, digest, and current binding/staleness status."""
    from kriya.workflow.proposal_store import ProposalStoreError, load_proposal, verify_persisted_proposal

    workspace_root = os.getcwd()
    try:
        persisted = load_proposal(proposal_id, workspace_root)
    except ProposalStoreError as e:
        click.secho(f"Cannot show proposal: [{e.reason_code}] {e.message}", fg="red", err=True)
        sys.exit(1)

    result = verify_persisted_proposal(persisted, workspace_root)
    p = persisted.proposal
    click.secho(f"Proposal ID: {persisted.proposal_id}", bold=True)
    click.echo(f"State: {persisted.approval_state}")
    click.echo(f"Authority: {p.authority}")
    click.echo(f"Target: {p.target_file}")
    click.echo(f"Member: {p.target_member}")
    click.echo(f"Proposed Change: {p.proposed_change}")
    click.echo("Must Preserve:")
    for item in p.must_preserve:
        click.echo(f"  - {item}")
    click.echo("Verification:")
    for item in p.verification:
        click.echo(f"  - {item}")
    click.echo(f"Proposal digest: {persisted.proposal_digest[:16]}...")
    if persisted.approved_digest:
        click.echo(f"Approved digest: {persisted.approved_digest[:16]}...")
    click.echo(f"Created: {persisted.created_at}")
    click.echo(f"Updated: {persisted.updated_at}")

    if result.tampered:
        click.secho("\nINTEGRITY: TAMPERED - stored digest does not match recomputed content.", fg="red", bold=True)
    elif not result.ok:
        click.secho(f"\nINTEGRITY: INVALID - {'; '.join(result.details)}", fg="red", bold=True)
    elif persisted.approval_state == "APPROVED" and not result.approved_and_valid:
        click.secho(f"\nINTEGRITY: APPROVED BUT STALE - {'; '.join(result.details)}", fg="yellow", bold=True)
    elif persisted.approval_state == "APPROVED":
        click.secho("\nINTEGRITY: APPROVED AND CURRENTLY VALID", fg="green", bold=True)
    else:
        click.secho("\nINTEGRITY: valid (untampered, repository/evidence still match)", fg="green")

@proposal_group.command(name="approve")
@click.argument('proposal_id')
@click.pass_context
def proposal_approve(ctx: click.Context, proposal_id: str) -> None:
    """Explicitly approve a PENDING_APPROVAL proposal - requires the exact
    persisted artifact to still be untampered and currently valid against
    the real repository/evidence. Never re-runs review or rebuilds the
    proposal. Never invokes generation."""
    from kriya.workflow.proposal_store import ProposalStoreError, approve_proposal

    workspace_root = os.getcwd()
    try:
        result = approve_proposal(proposal_id, workspace_root)
    except ProposalStoreError as e:
        click.secho(f"Cannot approve proposal: [{e.reason_code}] {e.message}", fg="red", err=True)
        sys.exit(1)

    if not result.ok:
        click.secho(f"Approval refused: {', '.join(result.reason_codes)}", fg="red", err=True)
        for d in result.details:
            click.echo(f"  - {d}", err=True)
        sys.exit(1)

    click.secho(f"Approved: {proposal_id} (digest {result.persisted.approved_digest[:16]}...)", fg="green", bold=True)
    click.echo("This records approval only - no source files were modified and no generation was invoked.")

@proposal_group.command(name="reject")
@click.argument('proposal_id')
@click.pass_context
def proposal_reject(ctx: click.Context, proposal_id: str) -> None:
    """Mark a proposal REJECTED - permanent; a rejected proposal can never
    be approved (create a new proposal instead)."""
    from kriya.workflow.proposal_store import ProposalStoreError, reject_proposal

    workspace_root = os.getcwd()
    try:
        persisted = reject_proposal(proposal_id, workspace_root)
    except ProposalStoreError as e:
        click.secho(f"Cannot reject proposal: [{e.reason_code}] {e.message}", fg="red", err=True)
        sys.exit(1)
    click.secho(f"Rejected: {persisted.proposal_id}", fg="yellow")

@proposal_group.command(name="execute")
@click.argument('proposal_id')
@click.option('--yes', '-y', is_flag=True, default=False,
              help="Auto-approve the generation workflow's own write-approval gate "
              "(and any knowledge-guard risk it surfaces) once this ALREADY-APPROVED "
              "proposal is confirmed still valid - does not and cannot approve the "
              "proposal itself, that only ever happens via `kriya proposal approve`.")
@click.pass_context
def proposal_execute(ctx: click.Context, proposal_id: str, yes: bool) -> None:
    """A3-P2: promote an APPROVED, currently-valid persisted proposal into a real
    generation run via Kriya's existing generation workflow.

    Refuses BEFORE invoking any generation if the proposal is PENDING_APPROVAL,
    REJECTED, tampered, or has drifted stale (target/evidence file changed, wrong
    workspace) since approval - `-y` here can never substitute for `kriya proposal
    approve <id>`, it only controls the generation run's own internal write-approval
    prompt once promotion has already been validated."""
    from kriya.workflow.proposal_promotion import ProposalPromotionError, execute_approved_proposal
    from kriya.workflow.proposal_store import ProposalStoreError

    cfg: AppConfig = _workflow_config(ctx.obj['config'])
    workspace_root = os.getcwd()

    llm = LLMClient(cfg)
    kernel = Kernel(config=cfg)
    we = WorkflowEngine(kernel, llm)

    def on_stream(step_name: str, token: str) -> None:
        click.echo(token, nl=False)
        sys.stdout.flush()

    def on_approval(files: List[Dict[str, str]], reason: str) -> Any:
        # OI-146: the reason is display text (redacted); the diff lines are the approval surface, shown as they are.
        if yes:
            click.secho(f"\n[Auto-Approving] Reason: {redact_text(reason)}", bold=True, fg="green")
            return True
        click.secho(f"\n[Escalation Review Needed] Reason: {redact_text(reason)}", bold=True, fg="yellow")
        for f in files:
            filepath = f.get("filepath", "")
            content = f.get("content", "")
            click.secho(f"\n--- Proposed changes for: {filepath} ---", bold=True, fg="cyan")
            lines = content.splitlines()
            click.echo("\n".join(lines[:15]))
            if len(lines) > 15:
                click.echo(f"... and {len(lines) - 15} more lines.")
        return _confirm_change("\nDo you approve applying these changes to the codebase?")

    async def run_execution() -> Dict[str, Any]:
        await kernel.start()
        try:
            return await execute_approved_proposal(
                proposal_id, workspace_root, we,
                knowledge_risk_confirmed=yes,
                stream_callback=on_stream,
                approval_callback=on_approval,
            )
        finally:
            await kernel.stop()

    try:
        with begin_mutating_run(workspace_root):
            res = asyncio.run(_closing(llm, run_execution()))
    except UncertainWorkspaceStateError as e:
        click.secho(f"\n[Recovery Required] {e}", bold=True, fg="red", err=True)
        sys.exit(1)
    except WorkspaceLockHeldError as e:
        click.secho(f"\n[Workspace Locked] {e}", bold=True, fg="red", err=True)
        sys.exit(1)
    except (ProposalPromotionError, ProposalStoreError) as e:
        reason_code = getattr(e, "reason_code", None) or ", ".join(getattr(e, "reason_codes", ()))
        click.secho(f"\nCannot execute proposal '{proposal_id}': [{reason_code}] {e}", fg="red", err=True)
        sys.exit(1)

    click.secho("\n=== Proposal Execution Completed ===", bold=True)
    if res.get("status") == "knowledge_gap":
        click.secho(
            "Blocked by a knowledge-guard gap - re-run with -y to accept the risk "
            "for this promoted goal (see `kriya generate --knowledge-policy` for the "
            "equivalent manual-goal behavior).", fg="yellow",
        )
        sys.exit(3)
    click.echo(json.dumps(res, indent=2, default=str))
    sys.exit(result_exit_code(res))  # S6: the one exit table (cli_output.result_exit_code)

@main.command(name="ask")
@click.argument('question')
@click.pass_context
def ask(ctx: click.Context, question: str) -> None:
    """Ask Kriya questions about the codebase."""
    cfg: AppConfig = ctx.obj['config']
    
    from kriya.analyzer.analyzer import RepositoryAnalyzer
    analyzer = RepositoryAnalyzer(os.getcwd())
    repo_model = analyzer.analyze()
    repo_context = repo_model.model_dump_json(indent=2)
    
    # Extract key file contents (build manifests, main files, readmes) to provide local content context
    ENTRYPOINT_MARKERS = {
        ".java": "public static void main",
        ".py": "__main__",
        ".rb": "__FILE__",
    }
    KEY_MANIFEST_FILES = {
        "pom.xml", "beans.xml", "build.gradle", "README.md", "package.json",
        "requirements.txt", "pyproject.toml", "setup.py", "Gemfile", "Cargo.toml", "go.mod",
    }
    key_files_context = ""
    for root, dirs, files_list in os.walk(os.getcwd()):
        dirs[:] = [d for d in dirs if d not in {".git", ".venv", "venv", "node_modules", "target", "build", "__pycache__", ".pytest_cache", ".kriya"}]
        for file in files_list:
            _, ext = os.path.splitext(file)
            if file in KEY_MANIFEST_FILES or ext.lower() in {".java", ".py", ".rb", ".xml", ".json", ".yaml", ".yml"}:
                full_path = os.path.join(root, file)
                try:
                    if os.path.getsize(full_path) > 20480:
                        continue
                    rel_path = os.path.relpath(full_path, os.getcwd())
                    with open(full_path, "r", encoding="utf-8", errors="replace") as fh:
                        file_content = fh.read()

                    # For java/py/ruby source files, prioritize main entry points or
                    # smaller scripts - skip large non-entry files to leave room for
                    # more relevant content. The entry-point marker is
                    # language-specific (Java's "public static void main" can never
                    # appear in a Python or Ruby file) - confirmed live as a real bug:
                    # using one marker for all three languages meant EVERY large
                    # Python/Ruby file got silently excluded regardless of whether it
                    # was the actual entry point, including Kriya's own cli.py.
                    marker = ENTRYPOINT_MARKERS.get(ext.lower())
                    if marker and marker not in file_content and len(file_content) > 3000:
                        continue

                    if len(key_files_context) < 30000:
                        key_files_context += f"\n=== File: {rel_path} ===\n{file_content}\n"
                except Exception as e:
                    logger.debug(f"Failed to read key file '{full_path}' for ask context: {e}")

    llm = LLMClient(cfg)
    
    system_prompt = (
        "You are Kriya, an expert codebase Q&A assistant.\n"
        "Your task is to answer the user's question about the repository based on the project layout, metadata, files context, and any web documentation context provided.\n"
        "If the user asks about a specific version of a framework/tool (e.g., Ignite 2.18.0) and you do not have local memory context or built-in specifics for it, state that you do not have its exact details and suggest they use 'kriya learn -u <url>' to teach you.\n"
        "Be concise, clear, and explain run/build scripts if requested."
    )
    
    import sys
    def on_stream(token: str):
        click.echo(token, nl=False)
        sys.stdout.flush()
        
    async def run_query():
        from kriya.memory.learned_knowledge import retrieve_learned_references
        from kriya.workflow.untrusted_context import fence_untrusted_reference

        retrieval = await retrieve_learned_references(cfg, question)
        for note in retrieval.warnings():
            click.secho(note, fg="yellow", err=True)
        user_prompt = (
            f"=== Repository Context ===\n{repo_context}\n\n"
            f"=== Key Files Context ===\n{key_files_context}\n\n"
            f"User Question: {question}"
            # Learned knowledge: reference data, fenced after the question.
            + fence_untrusted_reference(retrieval.render())
        )
        return await llm.complete(system_prompt, user_prompt, stream_callback=on_stream)
        
    try:
        asyncio.run(_closing(llm, run_query()))
        click.echo()
    except Exception as e:
        click.secho(f"Failed to fetch answer: {e}", fg="red")
        sys.exit(1)

@main.command(name="learn")
@click.option('--url', '-u', multiple=True, help="URL to read and persist in local memory.")
@click.option('--file', '-f', multiple=True, type=click.Path(exists=True, dir_okay=False), help="Local plain-text file containing reference documentation.")
@click.option('--text', '-t', multiple=True, help="Raw text rules to index directly.")
@click.pass_context
def learn(ctx: click.Context, url: List[str], file: List[str], text: List[str]) -> None:
    """Index web pages, local files, or raw inline text into Kriya's local RAG memory."""
    if not url and not file and not text:
        click.secho("Error: Must provide at least one of --url (-u), --file (-f), or --text (-t).", fg="red")
        sys.exit(1)
        
    cfg: AppConfig = ctx.obj['config']
    
    from kriya.config.resolution import ProjectStateError
    from kriya.memory.embedding import EmbeddingError, configured_client
    from kriya.memory.learned_knowledge import claim_learned_knowledge_store
    from kriya.memory.vector import LocalVectorStore
    from kriya.tools.web import fetch_url_text

    # C-05 (S3): what is taught here is THIS project's (the store is claimed and stamped for it); a store of another project, or one that
    # cannot be attributed, is refused before anything is fetched, embedded or written.
    try:
        learned_store_path = claim_learned_knowledge_store(cfg)
    except ProjectStateError as refusal:
        click.secho(f"Error [{refusal.reason_code}]: {refusal}", fg="red")
        sys.exit(1)

    embed_client = configured_client(cfg)
    embedding_failed_sources: List[str] = []

    vector_store = LocalVectorStore(learned_store_path)
    
    async def index_text_content(source_name: str, content: str):
        chunks = []
        chunk_size = 1000
        overlap = 150
        start = 0
        while start < len(content):
            chunks.append(content[start:start+chunk_size])
            start += chunk_size - overlap
            
        click.echo(f"Generating embeddings for {len(chunks)} chunks of {source_name}...")
        try:
            embeddings = await embed_client.get_embeddings(chunks)
        except EmbeddingError as error:
            # EMBEDDING-CONTRACT-001: nothing is written for a source whose
            # embeddings failed - never a placeholder vector.
            click.secho(
                f"Error: embedding failed for {source_name} ({error}); nothing was indexed for it. "
                "Check the embedding server and re-run this 'kriya learn' command.", fg="red",
            )
            embedding_failed_sources.append(source_name)
            return False

        # Clear existing learned chunks matching source_name
        vector_store.remove_learned_knowledge(source_name)

        import datetime
        fetch_date = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for chunk, emb in zip(chunks, embeddings, strict=True):
            vector_store.add_learned_knowledge(
                text=chunk,
                embedding=emb,
                model_name=cfg.embedding.model,
                dimensions=len(emb),
                provenance_url=source_name,
                fetch_date=fetch_date
            )
        click.secho(f"Successfully indexed: {source_name}", fg="green")
        
    async def process_sources():
        # 1. Process URL Web Sources
        #
        # Deliberately NOT gated by autonomy.egress_policy, unlike LLMClient.complete
        # (kriya/core/llm.py's is_local_url/EgressViolationError check) - considered
        # and explicitly decided against extending that check here. egress_policy's
        # local_only default guards against automatic, potentially-surprising network
        # calls a pipeline might make on its own (an LLM backend swap, generate's own
        # web_lookup_enabled-gated live lookup). A user typing a specific URL directly
        # into `learn -u` is itself the explicit, deliberate authorization - there's
        # no meaningfully more-consenting action Kriya could ask for. Blocking this
        # under local_only (Kriya's own default) would silently break `learn`'s own
        # documented, commonly-used URL-ingestion feature on every fresh install.
        for u in url:
            click.echo(f"Fetching and parsing web URL: {u}")
            try:
                content = await fetch_url_text(u)
                if not content:
                    click.secho(f"Empty content parsed from {u}", fg="yellow")
                    continue
                await index_text_content(u, content)
            except Exception as e:
                click.secho(f"Failed to index URL {u}: {e}", fg="red")

        # 2. Process Local File Sources
        for fp in file:
            click.echo(f"Reading local file: {fp}")
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                    content = fh.read()
                if not content.strip():
                    click.secho(f"Empty content in file {fp}", fg="yellow")
                    continue
                await index_text_content(fp, content)
            except Exception as e:
                click.secho(f"Failed to index file {fp}: {e}", fg="red")

        # 3. Process Direct Text Rules
        #
        # source_name must be a stable identity, not a per-invocation positional
        # index ("Manual Entry {N}") - index_text_content() always calls
        # remove_learned_knowledge(source_name) first as an intentional
        # dedup-on-re-learn mechanism (re-fetching the same URL/file should
        # replace its old chunks). Confirmed live as a real data-loss bug: a
        # positional index collides across SEPARATE, unrelated invocations
        # (today's 1st --text is always "Manual Entry 1", tomorrow's 1st
        # --text is too, even though they're unrelated facts) - deleting an
        # earlier taught fact just because a later, different one happened to
        # land on the same index. A content hash gives distinct texts distinct
        # identities while still correctly deduping a genuine re-teach of the
        # exact same text.
        for txt in text:
            if not txt.strip():
                continue
            content_hash = hashlib.sha256(txt.encode("utf-8")).hexdigest()[:10]
            src_name = f"Manual Entry ({content_hash})"
            click.echo(f"Indexing inline text: {src_name}")
            try:
                await index_text_content(src_name, txt)
            except Exception as e:
                click.secho(f"Failed to index text entry: {e}", fg="red")

        # Persist index changes and close connection
        vector_store.save()
        vector_store.close()
        
    try:
        asyncio.run(process_sources())
    except Exception as e:
        click.secho(f"Learning process failed: {e}", fg="red")
        sys.exit(1)
    if embedding_failed_sources:
        click.secho(f"Learning incomplete: embedding failed for {len(embedding_failed_sources)} source(s): "
                    f"{', '.join(embedding_failed_sources)}.", bold=True, fg="red")
        sys.exit(1)
    click.secho("Local knowledge base updated successfully.", bold=True, fg="green")

def _ordered_review_files(root: str, extensions: Sequence[str], ignore_dirs: Collection[str]) -> Iterator[Tuple[str, str]]:
    """The reviewable files under ``root`` as ``(repository-relative path, full path)``, in ONE canonical order: entries of every directory sorted by name, a subdirectory
    visited at its own position, so the sequence is the repository-relative paths in ascending order (REVIEW-FILE-ORDER-NONDETERMINISM-001). ``os.walk`` order is
    whatever the filesystem lists (APFS sorted, ext4 hash order), so the first-N selection and the batch composition differed between hosts for identical contents;
    nothing here depends on directory-entry, inode or enumeration order. Same filters as before: dot-directories and ``ignore_dirs`` are skipped, a symlinked directory
    is neither listed as a file nor descended into, an unreadable directory is skipped."""
    def walk(directory: str) -> Iterator[Tuple[str, str]]:
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            return
        for name in names:
            full = os.path.join(directory, name)
            if os.path.isdir(full):
                if os.path.islink(full) or name in ignore_dirs or name.startswith("."):
                    continue
                yield from walk(full)
            elif os.path.splitext(name)[1].lower() in extensions:
                yield os.path.relpath(full, root), full

    yield from walk(root)


def _design_stage_stop_exit(res: Dict[str, Any]) -> Optional[int]:
    """W3-5 (KERNEL-STAGE-STOP-NO-CATEGORY-001): a design-stage stop (the KnowledgeGuard gap, a rejected Planner response, a rejected Architect file list) is a typed
    result that ends the run BEFORE any generation, so by the stage-stop contract (pinned by tests/golden/kernel) it carries a ``status`` and a ``reason`` but no
    ``quality_gates_passed``. ``kriya fix`` used to index that key and surfaced the refusal as a ``KeyError``. Returns the process exit code after reporting such a
    stop, or None for every result that carries ``quality_gates_passed`` (the pre-existing branches). A knowledge gap exits 3, as the proposal executor does."""
    if "quality_gates_passed" in res or not res.get("status"):
        return None
    if res["status"] == "knowledge_gap":
        click.secho(
            "\n[STOPPED BEFORE GENERATION] knowledge_gap: the knowledge guard found libraries Kriya has no verified information for. Nothing was generated or applied. "
            "`kriya fix` has no knowledge-gap acknowledgement; see `kriya generate --knowledge-policy` / `--ack-knowledge-gap` for the equivalent manual-goal behavior.",
            fg="yellow", bold=True)
        return 3
    reason = res.get("reason") or "no reason recorded"
    click.secho(f"\n[STOPPED BEFORE GENERATION] {res['status']}: {reason}\nNothing was generated or applied.", fg="red", bold=True)
    return 1


def _project_refusal_code(res: dict) -> Optional[str]:
    """The project-state refusal a run result carries (C-05: one of PROJECT_STATE_REFUSALS), or None."""
    from kriya.config.resolution import PROJECT_STATE_REFUSALS

    codes = res.get("reason_codes") if isinstance(res, dict) else None
    return next((code for code in codes or () if code in PROJECT_STATE_REFUSALS), None)


@main.command(name="fix")
@click.option('--error', '-e', help="Compilation or test error log string. If omitted, reads from stdin.")
@click.option('--workspace', '-w', default=".", type=click.Path(exists=True, file_okay=False), help="Workspace directory path.")
@click.option('--yes', '-y', is_flag=True, help="Auto-approve patch application without prompting.")
@click.option('--resume', is_flag=True, default=False, help="Resume the most recently saved checkpoint for this workspace.")
@click.option('--resume-id', default=None, help="Resume a specific checkpoint by run_id instead of the latest one.")
@click.pass_context
def fix(ctx: click.Context, error: Optional[str], workspace: str, yes: bool, resume: bool, resume_id: Optional[str]) -> None:
    """Diagnose and automatically apply patches for compiler or test errors."""
    piped_stdin = not sys.stdin.isatty()
    if not error:
        if piped_stdin:
            error = sys.stdin.read()
        else:
            click.secho("Error: Must provide --error (-e) or pipe error log to stdin.", fg="red")
            sys.exit(1)
            
    if piped_stdin and not yes:
        click.secho("Error: Non-TTY (piped) input detected. You must specify the '--yes' (-y) flag to auto-approve patch application.", fg="red")
        sys.exit(1)
            
    cfg: AppConfig = _workflow_config(ctx.obj['config'], resume=resume, resume_id=resume_id, workspace=workspace)
    kernel = Kernel(config=cfg)
    llm = LLMClient(cfg)
    we = WorkflowEngine(kernel, llm)
    
    click.echo(f"Initiating diagnostic repair workflow on: {os.path.abspath(workspace)}")
    
    async def run_fix():
        def step_cb(step_name, content):
            # Review has a dedicated full-report surface below, or was already
            # shown in the approval context. A truncated preview would be a
            # second, less useful presentation of the same artifact.
            if step_name == "Review":
                return
            click.secho(f"\n[{step_name.upper()}]", bold=True, fg="cyan")
            click.echo(content[:300] + "..." if len(content) > 300 else content)
            
        def approval_cb(diffs, reason):
            return _fix_approval_decision(diffs, reason, yes)

        res = await we.run_generation_workflow(
            goal="Fix compilation/test failure",
            workspace_path=workspace,
            step_callback=step_cb,
            approval_callback=approval_cb,
            error_context=error,
            resume=resume,
            resume_id=resume_id,
            # PRD-020: the goal is Kriya's placeholder, not the user's words.
            requirements_from_goal=False,
        )
        if res.get("toolchain_warning"):
            click.secho(f"\n[TOOLCHAIN PREFLIGHT WARNING] {res['toolchain_warning']}", fg="yellow")
        if res.get("lsp_warning"):
            click.secho(f"\n[LSP WARNING] {res['lsp_warning']}", fg="yellow")
        if res.get("unresolved_skill_gaps"):
            click.secho(
                "\n[UNVERIFIED KNOWLEDGE] Generation proceeded without verified information for: "
                f"{', '.join(res['unresolved_skill_gaps'])}.",
                fg="yellow",
            )
        if res.get("skill_staleness_warnings"):
            for warning in res["skill_staleness_warnings"]:
                click.secho(f"\n[SKILL STALENESS] {warning}", fg="yellow")
        stage_stop_exit = _design_stage_stop_exit(res)
        if stage_stop_exit is not None:
            sys.exit(stage_stop_exit)
        if res.get("quality_gates_passed"):
            click.secho("\n[SUCCESS] Diagnostic repair completed successfully! Compiled and verified.", fg="green", bold=True)
        elif _project_refusal_code(res) is not None:
            # C-05 (S3): refused at the run entry (the configuration is another project's than the -w workspace). Nothing was attempted,
            # so this is never worded as a repair that failed.
            click.secho(f"\n[REFUSED] {_project_refusal_code(res)}: {res.get('error')}", fg="red", bold=True)
            click.echo("Run `kriya fix` from inside the project you want to repair.")
        elif res.get("final_review_refusal"):
            _echo_final_review_refusal(res)
        else:
            click.secho("\n[FAILURE] Repair attempts completed but compilation/tests still fail.", fg="red", bold=True)
            if res.get("failure_category"):
                click.echo(f"Failure category: {res['failure_category']}")
            _print_terminal_diagnostics(res)
            # PRV-17 preflight correction (2026-09-03): see the matching guard
            # above in this file's other quality-gates-failure branch - an
            # unauthorized/unrecoverable generation target reuses environment_
            # failure purely as its STOP mechanism, not as a real toolchain
            # problem, and must not print this Java/Maven-specific advice.
            if res.get("environment_failure") and res.get("failure_category") not in (
                "unauthorized_generation_target", "candidate_independent_deterministic_failure",
                "generation_budget_exhausted", "work_ceiling_exhausted", "containment_setup_failed", "regression_unattributed",
                "fallback_model_incompatible", "model_candidate_unavailable", "context_edit_protocol_unsatisfiable",
                "provider_contract_violation",
                "requirements_unresolved", "contract_registry_blocked", "goal_insufficient_for_verification",
                    "verification_authority_required", "verification_authority_unavailable",
                "static_analysis_blocked", "static_analysis_unknown", "static_analysis_unavailable",
                "workspace_commit_failed", "verifier_semantic_authority_required",
            ):
                click.secho(
                    f"\n[ENVIRONMENT/TOOLCHAIN ISSUE] {_stop_reason(res)}\n"
                    "Kriya stopped retrying early rather than burning its retry budget "
                    "re-generating code that could never fix this - run `kriya doctor` "
                    "to check your Java/Maven toolchain resolution.",
                    fg="yellow", bold=True
                )
            # VAL-001 G1-DEVINV2 (2026-09-20): see the matching branch above
            # in this file's other quality-gates-failure branch.
            if res.get("failure_category") == "regression_unattributed":
                click.secho(
                    f"\n[REGRESSION UNATTRIBUTED] {_stop_reason(res)}\n"
                    "Kriya stopped retrying early: the full-regression suite's aggregate "
                    "outcome changed relative to the captured PRE-mutation baseline, but "
                    "no specific test could be confirmed as caused by this candidate - "
                    "every per-test failure either matches the baseline exactly, or was "
                    "independently replayed (in isolation, against both a pristine and a "
                    "candidate copy) and could not be confirmed either way - an "
                    "indeterminate/non-reproducible result is never treated as a known "
                    "pre-existing failure, only as unattributable. "
                    "Investigate the full-regression output directly; further Developer "
                    "regeneration cannot resolve this.",
                    fg="yellow", bold=True
                )
            # PRV-17 (2026-09-08, P7 efficiency finding): see the matching
            # branch above in this file's other quality-gates-failure branch.
            if res.get("failure_category") == "candidate_independent_deterministic_failure":
                click.secho(
                    f"\n[DETERMINISTIC VALIDATOR DEFECT] {_stop_reason(res)}\n"
                    "Kriya stopped retrying early: replaying the same deterministic check "
                    "against an isolated copy of the pre-candidate baseline reproduced the "
                    "identical failure, proving no further Developer regeneration could "
                    "have fixed it - the defect is in the validator or build configuration "
                    "itself, not the generated code.",
                    fg="yellow", bold=True
                )
            # Demo-01 Finding 4 (2026-09-11): see the matching branch above
            # in this file's other quality-gates-failure branch.
            if res.get("failure_category") == "no_progress":
                click.secho(no_progress_stop_message(res.get("retry_progress")), fg="yellow")
            if res.get("failure_category") == "generation_budget_exhausted":
                click.secho(
                    f"\n[GENERATION BUDGET EXHAUSTED] {_stop_reason(res)}\n"
                    "Kriya stopped retrying because the configured generation time budget "
                    "ran out before another repair attempt could safely begin - this is a "
                    "terminal stop condition, not an environment/toolchain problem; running "
                    "`kriya doctor` will not help. Increase autonomy."
                    "generation_time_budget_seconds if this goal genuinely needs more time, "
                    "or reduce the plan's file scope. Any earlier, still-unresolved "
                    "engineering failure from a prior attempt (if one occurred) remains in "
                    "this run's own persisted gate_outcomes/trace record, distinct from this "
                    "stop reason.",
                    fg="yellow", bold=True
                )
            # SEC-001 (2026-09-11): see the matching branch above in this
            # file's other quality-gates-failure branch.
            _print_workspace_commit_failure(res)
            if res.get("failure_category") == "containment_setup_failed":
                click.secho(
                    f"\n[CONTAINMENT SETUP FAILED] {_stop_reason(res)}\n"
                    "Kriya stopped retrying because a required execution-containment "
                    "backend could not be established for a command that needed one - "
                    "this is a configuration/environment problem with the containment "
                    "backend itself (not the generated code), and `kriya doctor` will not "
                    "help. Check autonomy.containment_backend and the backend's own "
                    "availability.",
                    fg="yellow", bold=True
                )
            if res.get("run_id"):
                click.secho(
                    f"Checkpoint saved - re-run with the same --error and add "
                    f"--resume-id {res['run_id']} (or just --resume) to retry Developer generation "
                    "without redoing Plan/Design.",
                    fg="yellow"
                )
        # Stage 6 SME review, Finding 5 (2026-08-15): `fix` historically truncated
        # every step's content to 300 chars, including the Reviewer's full report,
        # and never printed the complete report. Review previews are now suppressed
        # above, so this block is the one full-report owner when an approval context
        # did not already present it. Same guard as `generate`: gated on
        # res.get("files") too, not just
        # res.get("review") alone - independent review caught that a human-rejected
        # approval-gate run sets "review" to a one-line rejection notice ("Rejected by
        # user during approval gate review.") with "files": [] - an unguarded reprint
        # would misleadingly label that notice as a "Reviewer Report".
        if (
            res.get("files") and res.get("review")
            and not res.get("review_included_in_approval")
            # PROMPT-BUDGET-FIT-001C: no review exists; the refusal was
            # already reported, and this candidate was not rejected.
            and not res.get("final_review_refusal")
        ):
            # Demo-01 Run A finding (2026-09-11) - same fix as `generate`
            # above: header must reflect accepted vs rejected disposition,
            # not just presence of a review. `fix` shares run_generation_
            # workflow() with `generate`, so ReviewerAgent.rejected_candidate_
            # system_prompt is already applied upstream for this case too.
            _print_static_analysis_banner(res)
            if res.get("quality_gates_passed"):
                click.secho("\n=== Reviewer Report & Run Instructions ===", bold=True, fg="cyan")
            else:
                click.secho(
                    "\n=== Rejected Candidate Review (diagnostic only - NOT applied to workspace) ===",
                    bold=True, fg="red",
                )
            click.echo(res.get("review"))
        return res

    fix_result: Optional[Dict[str, Any]] = None
    try:
        with begin_mutating_run(os.path.abspath(workspace)):
            fix_result = asyncio.run(_closing(llm, run_fix()))
    except UncertainWorkspaceStateError as e:
        click.secho(f"\n[Recovery Required] {e}", bold=True, fg="red")
        sys.exit(1)
    except WorkspaceLockHeldError as e:
        click.secho(f"\n[Workspace Locked] {e}", bold=True, fg="red")
        sys.exit(1)
    except Exception as e:
        # The class is read in the one place `generate` reads it (GenerateOutput.fail_with). No resume suggestion: whether a
        # run can resume is decided later by validate_resume_against_reality, with state this handler does not have.
        failure = GenerateOutput(False)
        failure.fail_with(e)
        click.secho(f"Error executing fix workflow: {failure.failure_line()}", fg="red")
        sys.exit(1)
    # W3-6 (KRIYA-FIX-EXIT-CODE-ZERO-ON-FAILURE-001): the exit status follows the terminal result exactly as `generate` and the proposal executor do - a repair that
    # did not pass its quality gates (or a result that carries no verdict) is never exit 0.
    sys.exit(result_exit_code(fix_result))  # S6: the one exit table (cli_output.result_exit_code)

@main.command(name="traces")
@click.option("-n", "--limit", type=int, default=None, show_default="20",
              help="Maximum number of most-recent runs to show. Use --all to show every run. (KUP --json: default 50, maximum 200.)")
@click.option("--all", "show_all", is_flag=True, help="Show all recorded runs, ignoring --limit.")
@click.option("--migrate-legacy", is_flag=True,
              help="Copy a pre-state-directory traces.db to the canonical state location. Refused if the "
              "canonical database already exists (histories are never merged); the source is kept.")
@click.option("--legacy-path", type=click.Path(), default=None,
              help="With --migrate-legacy: the exact traces.db to copy (absolute). Without it, only the "
              "historical default <install dir>/logs/traces.db is considered.")
@click.option("--json", "as_json", is_flag=True,
              help="KUP v1 (Kriya UI Protocol): one JSON envelope on stdout. Read-only inspection of a PUBLISHED "
                   "SNAPSHOT (never the live store), plus the explicit snapshot operations below.")
@click.option("--capabilities", is_flag=True, help="KUP: protocol versions, operations, identity and limits.")
@click.option("--snapshot", "acquire", is_flag=True,
              help="KUP: ACQUIRE a new consistent snapshot of the history store (SQLite online backup inside one read "
                   "transaction) into <state dir>/kup-snapshots and publish it. The only KUP operation that writes.")
@click.option("--workspace", "workspace", type=click.Path(), default=None,
              help="With --snapshot: refuse acquisition while a run is active for this workspace (policy). With a history read: only the runs whose "
                   "evidence manifest records this workspace.")
@click.option("--describe-workspace", "describe_workspace", type=click.Path(), default=None,
              help="KUP (GUI M5): read-only facts Kriya reports about this folder (identity, Git, recovery status, state directory). Opens nothing for writing.")
@click.option("--execution-preflight", "execution_preflight", type=click.Path(), default=None,
              help="KUP (GUI M6): what a run in this folder would be (configuration, state directory, models, authority). Read-only.")
@click.option("--launch-status", "launch_status", default=None,
              help="KUP (GUI M6): one desktop launch read back from durable records; requires --workspace.")
@click.option("--snapshots", "list_snaps", is_flag=True, help="KUP: list the published snapshots.")
@click.option("--verify", is_flag=True, help="With --snapshots: also verify every snapshot's digest.")
@click.option("--snapshot-verify", "verify_id", default=None,
              help="KUP: verify the SHA-256 of exactly this published snapshot (the host does this when it pins a snapshot; "
                   "per-query checks stay size/mtime only).")
@click.option("--snapshot-prune", "prune", is_flag=True, help="KUP: remove published snapshots beyond --keep and orphaned staging.")
@click.option("--keep", type=int, default=None, help="With --snapshot-prune: how many newest snapshots to keep (default 3; 0 removes all).")
@click.option("--snapshot-id", "snapshot_id", default=None,
              help="KUP: the published snapshot to read (REQUIRED for history reads; browsing is pinned to one id).")
@click.option("--cursor", default=None, help="KUP: opaque pagination cursor from a previous page of the SAME snapshot.")
@click.option("--run-id", "run_id", default=None, help="KUP: one run's stored row in recorded form.")
@click.option("--include-prompt", "include_prompt", is_flag=True, help="KUP: with --run-id, return the stored prompt_rendered instead (sensitive; explicit request only).")
@click.pass_context
def traces(ctx: click.Context, limit: Optional[int], show_all: bool, migrate_legacy: bool, legacy_path: Optional[str],
           as_json: bool, capabilities: bool, acquire: bool, workspace: Optional[str], list_snaps: bool, verify: bool,
           verify_id: Optional[str], prune: bool, keep: Optional[int], snapshot_id: Optional[str], cursor: Optional[str],
           run_id: Optional[str], include_prompt: bool, describe_workspace: Optional[str],
           execution_preflight: Optional[str] = None, launch_status: Optional[str] = None) -> None:
    """Show persistent run trace logs and metrics of past runs.

    With --json this is the KUP v1 read path (GUI M1 Phase C, handover/GUI-D4-READ-STRATEGY/03_GATE.md): it never
    bootstraps logging, never migrates or creates a schema, never opens the live store except for the explicit
    --snapshot acquisition, and reads history only from a published snapshot named by --snapshot-id."""
    from kriya.core.state_paths import (
        LegacyTraceMigrationError,
        StateDirectoryError,
        legacy_trace_db_path,
        migrate_legacy_trace_db,
    )

    config_error = ctx.obj.get('config_error')
    if config_error is not None and not as_json:
        click.secho(f"Error loading configuration: {_user_error_text(config_error)}", fg="red", err=True)
        sys.exit(1)
    kup_flags = any([capabilities, acquire, list_snaps, verify, verify_id, prune, keep is not None, snapshot_id, cursor, run_id, include_prompt, workspace, describe_workspace, execution_preflight, launch_status])
    if as_json:
        if migrate_legacy or legacy_path is not None or show_all:
            raise click.UsageError("--json (KUP) cannot be combined with --migrate-legacy, --legacy-path or --all")
        if config_error is not None:
            _traces_kup_config_error(config_error)
            return
        _traces_kup(ctx.obj['config'], limit, capabilities, acquire, workspace, list_snaps, verify, verify_id, prune, keep, snapshot_id, cursor, run_id, include_prompt, describe_workspace,
                    execution_preflight, launch_status)
        return
    cfg: AppConfig = ctx.obj['config']
    if kup_flags:
        raise click.UsageError("the KUP options (--capabilities, --snapshot, --snapshots, --snapshot-prune, --snapshot-verify, --snapshot-id, "
                               "--cursor, --run-id, --include-prompt, --workspace, --verify, --keep) require --json")
    # Text mode: byte-identical to the pre-KUP command. Logging is configured here (main() leaves it to traces).
    _bootstrap_logging(cfg)
    if limit is None:
        limit = 20
    if legacy_path is not None and not migrate_legacy:
        raise click.UsageError("--legacy-path is only used with --migrate-legacy")
    try:
        if migrate_legacy:
            try:
                migration = migrate_legacy_trace_db(cfg, legacy_path)
            except LegacyTraceMigrationError as error:
                click.secho(f"Migration refused: {error}", fg="red", err=True)
                sys.exit(1)
            click.echo(f"Copied {migration.runs} run(s) from {migration.source} to {migration.target}. "
                       "The legacy file was left in place.")
            return
        db_path = trace_db_path(cfg)
        legacy = legacy_trace_db_path(cfg)
    except StateDirectoryError as error:
        click.secho(f"Error: {error}", fg="red", err=True)
        sys.exit(1)

    def _legacy_notice() -> None:
        if legacy is not None:
            click.secho(
                f"Note: an older trace database exists at {legacy} (run history now lives in {db_path}). "
                "Run `kriya traces --migrate-legacy` to copy it (never merged or deleted).", fg="yellow", err=True,
            )

    if not os.path.exists(db_path):  # read-only: never creates the database
        click.echo("No run traces recorded yet.")
        _legacy_notice()
        return

    from kriya.core.db import get_connection
    conn = get_connection(db_path)
    cursor = conn.cursor()
    total = cursor.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    if total == 0:
        _legacy_notice()
    query = (
        "SELECT run_id, timestamp, goal, duration_sec, attempts, status, files_modified, "
        "failure_category, failure_report FROM runs ORDER BY timestamp DESC"
    )
    if not show_all:
        query += " LIMIT ?"
        cursor.execute(query, (limit,))
    else:
        cursor.execute(query)
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        click.echo("No run traces recorded yet.")
        return

    # MA7.6 (kriya/workflow/failure_reporting.py) - KIND is additive to,
    # never a replacement for, CATEGORY: CATEGORY answers "why did the
    # retry loop stop" (a stable value tests/test_traces_command.py
    # already asserts on literally), KIND answers "what kind of thing
    # kept failing" (derived from the real Failure.type of every failed
    # attempt) - a NULL/old-row failure_report degrades to a blank KIND,
    # not an error.
    click.secho(
        f"{'TIMESTAMP':<20} | {'STATUS':<10} | {'CATEGORY':<22} | {'KIND':<22} | "
        f"{'ATTEMPTS':<8} | {'DURATION':<10} | {'GOAL':<40}",
        bold=True,
    )
    click.echo("-" * 145)
    for _r_id, ts, goal, dur, att, status, _files, category, failure_report_json in rows:
        dur_str = f"{dur:.2f}s"
        status_color = "green" if status.lower() == "success" else "red"
        status_styled = click.style(f"{status:<10}", fg=status_color)
        category_str = category or ""
        try:
            entries = json.loads(failure_report_json) if failure_report_json else []
        except (TypeError, ValueError):
            entries = []
        kind_str = dominant_category(entries) or ""
        click.echo(
            f"{ts:<20} | {status_styled} | {category_str:<22} | {kind_str:<22} | "
            f"{att:<8} | {dur_str:<10} | {redact_text(goal)[:40]:<40}"  # S2b: redact BEFORE the cut (S2M24)
        )

    if not show_all and total > len(rows):
        click.echo(f"\nShowing {len(rows)} of {total} recorded runs. Use -n/--limit or --all to see more.")



def _traces_kup_config_error(error: Exception) -> None:
    """D-7: a SEC-009 refusal is the typed CONFIG_AUTHORITY_REFUSED; any other load failure is CONFIG_LOAD_FAILED.
    Never a trust-file injection, never a retry with broader permission."""
    sys.dont_write_bytecode = True
    from kriya.config.authority import ConfigAuthorityError
    from kriya.kup.inspect import encode_response, error_envelope
    from kriya.kup.policy import CONFIG_AUTHORITY_REFUSED, CONFIG_LOAD_FAILED

    code = CONFIG_AUTHORITY_REFUSED if isinstance(error, ConfigAuthorityError) else CONFIG_LOAD_FAILED
    click.echo(encode_response(error_envelope("unknown", "cli", code, _user_error_text(error))))


def _traces_kup(cfg: AppConfig, limit: Optional[int], capabilities: bool, acquire: bool, workspace: Optional[str],
                list_snaps: bool, verify: bool, verify_id: Optional[str], prune: bool, keep: Optional[int], snapshot_id: Optional[str],
                cursor: Optional[str], run_id: Optional[str], include_prompt: bool, describe_workspace: Optional[str] = None,
                execution_preflight: Optional[str] = None, launch_status: Optional[str] = None) -> None:
    """Translate the KUP flag grammar into one operation request and print its envelope (exit 0; typed errors are
    envelopes, so the host can tell a protocol refusal from a crash)."""
    sys.dont_write_bytecode = True  # nothing the KUP path imports from here on writes bytecode
    from kriya.kup.cli_ops import run_kup_operation
    from kriya.kup.inspect import encode_response, error_envelope
    from kriya.kup.policy import INVALID_REQUEST

    modes = [name for name, flag in (("capabilities", capabilities), ("snapshot.acquire", acquire), ("snapshot.list", list_snaps),
                                     ("snapshot.prune", prune), ("snapshot.verify", bool(verify_id)),
                                     ("workspace.describe", bool(describe_workspace)),
                                     ("execution.preflight", bool(execution_preflight)),
                                     ("launch.status", bool(launch_status)),
                                     ("history", bool(snapshot_id or run_id or cursor or include_prompt))) if flag]
    if not modes:
        modes = ["history"]  # plain `--json [-n N]`: a history read, which requires --snapshot-id (typed below)
    if len(modes) != 1:
        click.echo(encode_response(error_envelope("unknown", "cli", INVALID_REQUEST,
                                                  "choose exactly one of --capabilities, --snapshot, --snapshots, --snapshot-prune, --snapshot-verify, --describe-workspace, --execution-preflight, --launch-status, or a history read (--snapshot-id ...)")))
        return
    mode = modes[0]
    request: Dict[str, Any]
    if mode == "capabilities":
        request = {"operation": "capabilities"}
    elif mode == "snapshot.acquire":
        request = {"operation": "snapshot.acquire", "workspace": os.path.abspath(workspace) if workspace else None}
    elif mode == "snapshot.list":
        request = {"operation": "snapshot.list", "verify": verify}
    elif mode == "snapshot.prune":
        request = {"operation": "snapshot.prune", "keep": keep}
    elif mode == "snapshot.verify":
        request = {"operation": "snapshot.verify", "snapshot_id": verify_id}
    elif mode == "workspace.describe":
        request = {"operation": "workspace.describe", "workspace": describe_workspace}
    elif mode == "execution.preflight":
        request = {"operation": "execution.preflight", "workspace": execution_preflight}
    elif mode == "launch.status":
        request = {"operation": "launch.status", "workspace": os.path.abspath(workspace) if workspace else None, "launch_id": launch_status}
    else:
        if run_id is not None:
            if cursor is not None or limit is not None:
                click.echo(encode_response(error_envelope("history.detail", "cli", INVALID_REQUEST, "--run-id cannot be combined with -n/--cursor")))
                return
            request = {"operation": "history.prompt" if include_prompt else "history.detail", "snapshot_id": snapshot_id, "run_id": run_id}
        else:
            if include_prompt:
                click.echo(encode_response(error_envelope("history.prompt", "cli", INVALID_REQUEST, "--include-prompt requires --run-id")))
                return
            request = {"operation": "history.list", "snapshot_id": snapshot_id, "limit": limit, "cursor": cursor,
                       **({"workspace": os.path.abspath(workspace)} if workspace else {})}
    click.echo(encode_response(run_kup_operation(cfg, request)))

if __name__ == '__main__':
    main()

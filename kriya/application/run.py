"""RunService (slice B3): what a run in a folder would be, the launch read back from durable records, and the composition of a run.

Extracted unchanged from ``kriya/kup/execution.py`` (GUI M6: ``execution.preflight`` and ``launch.status``) and from the ``kriya generate``
composition in ``kriya/cli.py`` (``_generate_impl``: the engine built from the CLI's own composition names and bound to the operator's
artifacts; ``_mark_run_in_progress``).

``preflight`` answers, before Start Run, what a run in this folder would be: which configuration Kriya would load, where it would record
its state, which models it would route to, what security authority applies, and whether the cockpit could observe the result. It is
computed by the SAME resolution a terminal ``kriya generate`` performs when run from that folder (the process working directory decides
configuration discovery - kriya/config/resolution.py): ``ConfigService.resolve(ctx)`` (CONFIG, since D3; before, the caller's ``load_in``)
temporarily enters the folder under CONTEXT's one working-directory lock. Nothing is cached: every call
resolves again, so an approval granted or revoked a moment ago is seen. The host displays the answer and decides nothing from it; the
launched process re-runs the same function and refuses on any blocker, so the preflight cannot be forged by the host.

``status`` reads one launch back from durable records only: the launch record, the RunRecord, the attempt-evidence store and the
workspace run lock. It never infers an outcome from a process exit; a launch that is not ENDED and whose lock is free is reported as
``interrupted`` (the run did not seal), which is neither success nor a failure Kriya recorded.

``start`` builds the engine of one run from ``RunServiceDeps``: the composition names the CLI owns and tests patch (``kriya.cli.LLMClient``,
``Kernel``, ``WorkflowEngine``) are passed in, looked up by the CLI at call time, so a patch of ``kriya.cli.<name>`` is what runs. The
binding of the operator artifacts happens before it, in the CLI (each has its own refusal text and exit); ``start`` attaches them.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from kriya.application.evidence import store_summary
from kriya.application.services import EVIDENCE_STORE_UNREADABLE, LAUNCH_NOT_FOUND, ApplicationRefusal
from kriya.config.authority import AutonomyModeError, autonomy_mode_of, is_human_in_the_loop
from kriya.config.service import ConfigService, ResolvedConfiguration
from kriya.context.model import RequestContext
from kriya.context.workspace_identity import workspace_identity
from kriya.control.launch import PHASE_ENDED, PHASE_STARTING
from kriya.control.persistence import UnreadableRunRecordError, load_launch_record, load_run_record
from kriya.control.recovery import STATUS_CLEAN, STATUS_RUN_ACTIVE, assess_recovery
from kriya.control.run_ownership import probe_run_lock
from kriya.core.state_paths import StateDirectoryError, resolve_state_directory, trace_db_path
from kriya.foundation.redaction import redact_text, redact_value, safe_endpoint
from kriya.policy.approval import (
    KIND_VERIFIER_REPAIR,
    KIND_VERIFIER_SEMANTIC,
    verifier_repair_entry_verified,
    verifier_semantic_entry_verified,
)

logger = logging.getLogger(__name__)

ToolVisibility = Callable[[], List[Dict[str, Any]]]

KNOWLEDGE_POLICY = "strict"
INTERACTION_REVIEW = ("A change Kriya proposes is held for your review in this window and applied only if you approve it. Any other step that needs a human "
                      "decision (a knowledge-gap acknowledgement, a skill choice, a command approval) stops the run instead of being approved for you.")
INTERACTION_NO_REVIEW = ("This folder's configuration sets the autonomy mode to {mode!r}: a routine change is not held for review by this configuration (a change that "
                         "touches a sensitive path or exceeds the risk threshold still is). Any other step that needs a human decision (a knowledge-gap "
                         "acknowledgement, a skill choice, a command approval) stops the run instead of being approved for you.")
INTERACTION_UNKNOWN = ("The configuration could not be resolved, so how changes are approved is unknown. Any step that needs a human decision stops the run "
                       "instead of being approved for you.")


def _interaction(cfg: Any) -> Dict[str, Any]:
    """How a change is approved in a run here, from the RESOLVED configuration (shown, never changed): the autonomy mode is the operator's, the app has no selector."""
    if cfg is None:
        return {"approvals": "unknown", "autonomy_mode": None, "knowledge_policy": KNOWLEDGE_POLICY, "note": INTERACTION_UNKNOWN}
    try:
        mode = autonomy_mode_of(cfg)  # OI-135: the fail-closed reader; a malformed mode is shown as unknown, never as a mode
    except AutonomyModeError:
        return {"approvals": "unknown", "autonomy_mode": None, "knowledge_policy": KNOWLEDGE_POLICY, "note": INTERACTION_UNKNOWN}
    if is_human_in_the_loop(mode):
        return {"approvals": "change_review", "autonomy_mode": mode, "knowledge_policy": KNOWLEDGE_POLICY, "note": INTERACTION_REVIEW}
    return {"approvals": "configured_mode", "autonomy_mode": mode, "knowledge_policy": KNOWLEDGE_POLICY, "note": INTERACTION_NO_REVIEW.format(mode=mode)}
DISCOVERY = ("Configuration is discovered from the process working directory, which is this folder - the same as running `kriya generate` "
             "here. A kriya.yaml at the root of the repository that contains this folder (this folder itself when it is in no repository), else the Kriya "
             "installation, is read; fields only the operator may set need a durable approval.")

TOOLCHAIN_NOTE = ("Visibility under this process's own environment (a fixed PATH; no login shell). Which tools a goal needs is only known while the workflow runs; "
                  "a missing tool then ends the run with Kriya's own typed failure.")

def _blocker(code: str, message: str) -> Dict[str, str]:
    return {"code": code, "message": message}


def _model_identity(cfg) -> Dict[str, Any]:
    llm = cfg.llm
    roles = {}
    for role in ("planner", "architect", "reviewer", "run_verifier", "skill_gap", "spec_compliance"):
        override = getattr(getattr(cfg.agent_llms, role, None), "llm", None)
        if override is not None:
            roles[role] = override.model
    # WAVE8 OI-156: the preflight reaches the 0600 launch record and execution.preflight, so it carries the endpoint as it may be SHOWN
    # (scheme, host, port, path: the one display rule of the redaction owner); the runtime keeps the original in memory (cfg.llm.base_url).
    return {"provider": llm.provider, "model": llm.model, "endpoint": safe_endpoint(llm.base_url), "context_window": llm.context_window,
            "fallback_chain": [entry.model for entry in cfg.llm_chain], "role_overrides": roles}


MODELS_NOT_QUALIFIED = "MODELS_NOT_QUALIFIED"
CONFIGURE_HINT = ("Create the project configuration Kriya recommends (Configure this project), or qualify the models with "
                  "`kriya model qualify --model <model>`, then check again.")


def _unconfigured_model_blocker(cfg, workspace: str) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """DESKTOP-ONBOARDING-001 (owner ruling 2026-12-03): a folder with NO configuration file runs on the built-in defaults, assessed with
    the enumeration production admission and the doctor use (every role's every binding, each inference identity), fresh (the kup-stdio
    service is long-lived and the model server can stop). MODEL-QUALIFICATION-ADVISORY-001 (owner GO 2026-12-12): (blocker, caution) -
    only a binding admission would refuse (``model_qualification.admission_outcome``: runtime not identifiable, a failed operation case,
    a required operation the server does not advertise) blocks; an untested, stale or partially qualified one is a caution. An
    assessment that cannot run, or a model server that does not answer, establishes nothing: blocked, with what was measured."""
    from kriya.qualification.service import (
        ADMISSION_BLOCKED,
        QUALIFIED,
        admission_caution_message,
        assess_with_probe,
        entry_admission,
    )

    try:
        roles, statuses, probes = assess_with_probe(cfg, workspace_root=workspace)
    except Exception as error:  # fail closed: an unassessable binding is not admitted
        return _blocker(MODELS_NOT_QUALIFIED, f"this folder has no Kriya configuration, and whether the default models can run on this "
                                              f"computer could not be determined ({type(error).__name__}: {error}). {CONFIGURE_HINT}"), None
    if statuses == {QUALIFIED}:
        return None, None
    entries = [{"role": role, **entry} for role, items in roles.items() for entry in items]
    blocked = [entry for entry in entries if entry_admission(entry) == ADMISSION_BLOCKED]
    if blocked:
        silent = [probe for probe in probes if not probe.get("answered")]
        if probes and len(silent) == len(probes):
            why = f"the model server did not answer ({silent[0].get('problem') or 'no version reported'})"
        else:
            found = sorted({f"{entry.get('model')} is {entry.get('status')}: {'; '.join(entry.get('admission_reasons') or entry.get('reasons') or ())}"
                            for entry in blocked})
            why = "; ".join(found[:4]) or "no model binding could be assessed"
        return _blocker(MODELS_NOT_QUALIFIED, f"this folder has no Kriya configuration, and the default models a run here would use cannot "
                                              f"run on this computer: {why}. {CONFIGURE_HINT}"), None
    cautions = [entry for entry in entries if entry.get("status") != QUALIFIED]
    return None, admission_caution_message({"cautions": cautions})


def _configured_model_blocker(cfg, workspace: str) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """DESKTOP-CONFIG-001: a CONFIGURED folder whose configuration enforces model admission (the production runtime profile) is not Ready while
    admission would refuse a binding it can dispatch (``model_qualification.admit_run``), so the desktop says so now, in admission's own
    words, instead of after Start Run. MODEL-QUALIFICATION-ADVISORY-001: (blocker, caution) - ``run_admission``'s decision, unchanged: its
    refusal is the blocker, its cautions (bindings admitted without full qualification) one concise caution. Nothing is assessed when
    admission is not enforced. An assessment that cannot run is reported, never treated as admitted."""
    from kriya.core.model_qualification import (
        admission_caution_message,
        admission_enforced,
        admission_refusal_message,
        run_admission,
    )

    try:
        if not admission_enforced(cfg):
            return None, None
        decision = run_admission(cfg, workspace_root=workspace)
    except Exception as error:  # fail closed: an unassessable binding is not admitted
        return _blocker(MODELS_NOT_QUALIFIED, f"whether this folder's models can run could not be determined ({type(error).__name__}: "
                                              f"{redact_text(str(error))[:300]}); a run here would be refused before any model call"), None
    if decision["admitted"]:
        caution = admission_caution_message(decision)
        return None, redact_text(caution)[:1500] if caution else None
    return _blocker(MODELS_NOT_QUALIFIED, redact_text(admission_refusal_message(decision))[:1500]
                    + " Open Settings to choose another model, or qualify one (Qualify)."), None


def build_preflight(workspace: str, cockpit_state_directory: Optional[str], *, resolved: ResolvedConfiguration,
                    tool_visibility: ToolVisibility) -> Dict[str, Any]:
    """The preflight document for a canonical ``workspace``. ``cockpit_state_directory`` is where the reading side looks (None when the caller
    is the launched process itself, which cannot know). ``resolved`` is the folder's configuration (``ConfigService.resolve``) and
    ``tool_visibility`` reports the toolchains (a process probe of the caller)."""
    blockers: List[Dict[str, str]] = []
    # MODEL-QUALIFICATION-ADVISORY-001: what a person should know before starting, which does not stop a start (shown beside Start Run).
    cautions: List[str] = []
    state, cfg, authority, failure = resolved.as_load_in()
    if failure is not None:
        blockers.append(failure)
    assessment = assess_recovery(workspace)
    holder = probe_run_lock(workspace)
    if holder is not None:
        blockers.append(_blocker("RUN_ACTIVE", f"another Kriya run already owns this folder ({holder})"))
    elif assessment.status != STATUS_CLEAN:
        blockers.append(_blocker("RECOVERY_REQUIRED", f"the folder's last run left it in state {assessment.status}; recover it (kriya runs recover) before starting another"))
    tools = tool_visibility()
    git_entry = next((t for t in tools if t["tool"] == "git"), None)
    if git_entry is not None and not git_entry["available"]:
        # traced from a real run: every run creates an isolated generation sandbox with git, so a git that does not run fails the run at its first step
        why = git_entry.get("reason") or "is not on this process's PATH"
        later = f"; a working copy exists later on PATH ({git_entry['alternatives'][0]}) but a run executes the first" if git_entry.get("alternatives") else ""
        blockers.append(_blocker("TOOL_UNAVAILABLE", f"git is required for every run and {why}{later}"))
    configuration: Dict[str, Any] = {
        "status": "loaded" if cfg is not None else ("refused" if authority["status"] == "refused" else "failed"),
        "source": (state.config_source or "packaged_default") if state is not None else "unreadable",
        "file": state.config_path if state is not None else None, "directory": workspace, "discovery": DISCOVERY,
        "authority": authority, "fingerprint": None,
    }
    runtime_state: Dict[str, Any] = {"directory": None, "source": None, "cockpit_directory": cockpit_state_directory, "observable_by_cockpit": None}
    model: Optional[Dict[str, Any]] = None
    if cfg is not None:
        from kriya.control.checkpoint import compute_config_fingerprint

        configuration["fingerprint"] = compute_config_fingerprint(cfg.model_dump())
        model = _model_identity(cfg)
        if configuration["file"] is None:  # the folder's own answer to "unconfigured" - the same test the desktop's setup card uses
            unqualified, model_caution = _unconfigured_model_blocker(cfg, workspace)
        else:
            unqualified, model_caution = _configured_model_blocker(cfg, workspace)
        if unqualified is not None:
            blockers.append(unqualified)
        if model_caution:
            cautions.append(model_caution)
        try:
            directory, source = resolve_state_directory(cfg)
        except StateDirectoryError as error:
            blockers.append(_blocker("STATE_DIRECTORY_INVALID", str(error)))
        else:
            runtime_state.update(directory=directory, source=source)
            if cockpit_state_directory is not None:
                same = os.path.realpath(directory) == os.path.realpath(cockpit_state_directory)
                runtime_state["observable_by_cockpit"] = same
                if not same:
                    blockers.append(_blocker(
                        "STATE_DIRECTORY_NOT_OBSERVABLE",
                        f"a run here would record into {directory}, but this cockpit reads {cockpit_state_directory}; its progress and result would not appear"))
    return {
        "ready": not blockers, "blockers": blockers,
        # MODEL-QUALIFICATION-ADVISORY-001: present only when there is one (an unchanged preflight stays byte-identical).
        **({"cautions": cautions} if cautions else {}),
        "workspace": {"path": workspace, "identity": workspace_identity(workspace), "name": os.path.basename(workspace.rstrip(os.sep)) or workspace},
        "configuration": configuration, "state": runtime_state, "model": model,
        "recovery": {"status": assessment.status, "run_active": assessment.status == STATUS_RUN_ACTIVE},
        "interaction": _interaction(cfg),
        "toolchains": {"tools": tools, "note": TOOLCHAIN_NOTE},
    }


def _launch_view(record: Dict[str, Any]) -> Dict[str, Any]:
    """The launch record as SHOWN: through the one redaction owner (S2c survey, the OI-131 rule). A command a runtime review
    refused because it carries a secret is recorded in ``approval_required`` as the CLI callback received it; the record
    on disk keeps those bytes (raw retention is S20's, OI-134), the view never does. A pending runtime review's commands
    are secret-free by construction (launch_approval.build_pending_runtime), so the view leaves them byte-identical."""
    keys = ("launch_id", "workspace", "requested_at", "goal", "options", "phase", "run", "ended", "history", "approval_required", "declined_decisions", "pending_approval", "approval_history")
    view = {key: record.get(key) for key in keys}
    # A verifier-repair authorization review is served with Kriya's own read-time proof (computed on the RECORD, before any display redaction): the recorded
    # verifier source and contract are the bytes its fingerprint binds. The host and the renderer never offer an approval for a review that is not verified.
    for key in ("pending_approval", "approval_history"):
        entries = view[key] if isinstance(view[key], list) else [view[key]]
        proved = [{**entry, "verified": verifier_repair_entry_verified(entry)} if isinstance(entry, dict) and entry.get("kind") == KIND_VERIFIER_REPAIR
                  # VERIFIER-SEMANTIC-REVIEW-001: the same read-time proof for the verifier semantic review (its own fingerprint over its own bindings)
                  else {**entry, "verified": verifier_semantic_entry_verified(entry)} if isinstance(entry, dict) and entry.get("kind") == KIND_VERIFIER_SEMANTIC
                  else entry
                  for entry in entries]
        view[key] = proved if isinstance(view[key], list) else proved[0]
    process = record.get("process")
    view["process"] = {"pid": process.get("pid")} if isinstance(process, dict) else None
    return redact_value(view)


def _run_record_view(workspace: str, run_id: str) -> Dict[str, Any]:
    try:
        record = load_run_record(workspace, run_id)
    except UnreadableRunRecordError as error:
        return {"found": False, "unreadable": error.reason}
    if record is None:
        return {"found": False, "unreadable": None}
    return {"found": True, "unreadable": None, "lifecycle_state": record.lifecycle_state.value, "terminal_status": record.terminal_status,
            "commit_result": record.commit_result, "revision": record.revision}


def _liveness(phase: str, lock_held: bool) -> str:
    """ENDED is the launching process's own seal. Otherwise the kernel lock - the workspace's only ownership authority - says whether a run
    is live; a RUNNING launch whose lock is free did not seal."""
    if phase == PHASE_ENDED:
        return "ended"
    if lock_held:
        return "live"
    return "starting" if phase == PHASE_STARTING else "interrupted"




def launch_status(cfg, workspace: str, launch_id: str) -> Dict[str, Any]:
    try:
        record = load_launch_record(workspace, str(launch_id))
    except UnreadableRunRecordError as error:
        raise ApplicationRefusal(EVIDENCE_STORE_UNREADABLE, f"the launch record cannot be trusted: {error.reason}", path_kind="launch") from error
    if record is None:
        raise ApplicationRefusal(LAUNCH_NOT_FOUND, f"no launch {launch_id} is recorded for this folder", reason="not_recorded")
    phase = str(record.get("phase"))
    holder = probe_run_lock(workspace)
    lock_held = holder is not None and f"run_id={launch_id}," in holder  # the lock's own diagnostic text; ownership itself is the kernel lock
    run = record.get("run")
    run_id = run.get("run_id") if isinstance(run, dict) else None
    return {
        "launch": _launch_view(record),
        "run_record": _run_record_view(workspace, str(run_id)) if run_id else {"found": False, "unreadable": None},
        "evidence": store_summary(cfg, str(run_id)) if run_id else {"state": "absent", "line_count": None, "sealed": False},
        "workspace_lock": {"held": holder is not None, "held_by_this_launch": lock_held},
        "liveness": _liveness(phase, lock_held),
        "liveness_note": "DERIVED from the launch phase and the workspace run lock; a process exit alone is never the outcome",
    }

@dataclass(frozen=True)
class RunServiceDeps:
    """The composition names of ``kriya generate`` (kriya/cli.py keeps them: they are the documented patch points)."""

    LLMClient: Callable[..., Any]  # noqa: N815 - the CLI's own class name, passed through unchanged
    Kernel: Callable[..., Any]  # noqa: N815 - idem
    WorkflowEngine: Callable[..., Any]  # noqa: N815 - idem


@dataclass(frozen=True)
class RunArtifacts:
    """The operator artifacts bound before any model call (each already loaded and verified by its own loader), or None."""

    acceptance: Any = None
    acceptance_approval: Any = None
    requirement_contract: Any = None
    requirement_dispositions: Any = None
    verification_authority_bundle: Any = None


@dataclass(frozen=True)
class RunHandle:
    """The composed run: the LLM client, the kernel and the engine, in the construction order of ``kriya generate``."""

    llm: Any
    kernel: Any
    engine: Any


class RunService:
    def __init__(self, config: Optional[ConfigService] = None) -> None:
        self._config = config if config is not None else ConfigService()

    def preflight(self, ctx: RequestContext, cfg, workspace: str, *, tool_visibility: ToolVisibility) -> Dict[str, Any]:
        """``execution.preflight`` for the admitted folder ``workspace``, observed from the cockpit's own state directory."""
        from kriya.application.services import CONFIG_LOAD_FAILED

        try:
            cockpit_state, _source = resolve_state_directory(cfg)
        except StateDirectoryError as error:
            raise ApplicationRefusal(CONFIG_LOAD_FAILED, str(error)) from error
        resolved = self._config.resolve(ctx)
        data = build_preflight(workspace, cockpit_state, resolved=resolved, tool_visibility=tool_visibility)
        # Project health (product/demo-72h): the capability rows no other answer states, from the folder's RESOLVED configuration - the read side only; the launch record
        # keeps the resolution alone (a launched process re-derives nothing from these).
        from kriya.application.readiness import capability_rows

        _state, folder_cfg, _authority, _failure = resolved.as_load_in()
        data["health"] = capability_rows(folder_cfg, state_directory=data["state"]["directory"])
        # SECURITY DEMONSTRATION: the file protections run against a disposable folder, so the cockpit can show REAL refusals with their typed reasons (kriya/policy/security_demonstration.py).
        from kriya.policy.security_demonstration import demonstrate

        data["security"] = {"demonstrations": demonstrate()}
        return data

    def build_preflight(self, ctx: RequestContext, workspace: str, cockpit_state_directory: Optional[str], *,
                        tool_visibility: ToolVisibility) -> Dict[str, Any]:
        """The preflight document itself (the launched process passes ``cockpit_state_directory=None``: it cannot know where a reader looks).
        ``ctx.workspace`` is the folder ``workspace`` (its canonical root): its configuration is resolved there."""
        return build_preflight(workspace, cockpit_state_directory, resolved=self._config.resolve(ctx), tool_visibility=tool_visibility)

    def status(self, ctx: RequestContext, cfg, workspace: str, launch_id: str) -> Dict[str, Any]:
        """``launch.status`` of launch ``launch_id`` (validated by the caller) in the admitted folder ``workspace``."""
        return launch_status(cfg, workspace, launch_id)

    def log(self, ctx: RequestContext, cfg, run_id: str, offset: int, limit: int) -> Dict[str, Any]:
        """``run.log``: one page of the redacted per-run application log of ``run_id`` (kriya/application/run_log.py), read from the log directory ``cfg`` resolves (never a caller-supplied path)."""
        from kriya.application.run_log import LOG_DIRECTORY_UNAVAILABLE, _unavailable, read_run_log

        log_directory = self._config.log_directory(cfg)
        if log_directory is None:
            return _unavailable(run_id, LOG_DIRECTORY_UNAVAILABLE)
        return read_run_log(log_directory, run_id, offset, limit)

    def start(self, ctx: RequestContext, cfg, artifacts: RunArtifacts, deps: RunServiceDeps) -> RunHandle:
        """The engine of one ``kriya generate`` run, composed from the CLI's names and bound to the operator artifacts."""
        llm = deps.LLMClient(cfg)
        kernel = deps.Kernel(config=cfg)
        we = deps.WorkflowEngine(kernel, llm)
        we.acceptance = artifacts.acceptance
        we.acceptance_approval = artifacts.acceptance_approval
        we.requirement_contract = artifacts.requirement_contract
        we.requirement_dispositions = artifacts.requirement_dispositions
        we.verification_authority_bundle = artifacts.verification_authority_bundle
        we.verification_authorities = (artifacts.verification_authority_bundle.authority(),) if artifacts.verification_authority_bundle is not None else ()
        return RunHandle(llm=llm, kernel=kernel, engine=we)

    def mark_in_progress(self, ctx: RequestContext, cfg, run_id: Optional[str], goal: str) -> None:
        """Overwrite a transient ``knowledge_gap`` trace row with an honest ``in_progress`` marker the instant a knowledge-gap retry starts
        executing the real generation run (the full rationale is on ``kriya.cli._mark_run_in_progress``). Best effort like every other
        trace write: a failure here never blocks the retry."""
        if not run_id:
            return
        try:
            from kriya.control.trace import TraceLogger
            TraceLogger(trace_db_path(cfg)).log_run(
                run_id=run_id,
                goal=goal,
                duration_sec=0.0,
                attempts=0,
                status="in_progress",
                files_modified=[],
                workspace_identity=getattr(cfg, "_project_identity", None),  # C-05: written between runs; the project the configuration is bound to
            )
        except Exception as trace_ex:
            logger.warning(f"Failed to mark run '{run_id}' in_progress: {trace_ex}")


__all__ = ["DISCOVERY", "MODELS_NOT_QUALIFIED", "INTERACTION_NO_REVIEW", "INTERACTION_REVIEW", "INTERACTION_UNKNOWN", "KNOWLEDGE_POLICY", "RunArtifacts", "RunHandle",
           "RunService", "RunServiceDeps", "TOOLCHAIN_NOTE", "build_preflight"]

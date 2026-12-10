"""The ``KriyaClient`` contract (slice B4; MODULE-CONTRACTS §16): the semantic boundary every Kriya front end talks to.

``KriyaClient`` is a Protocol: the desktop's KUP adapter and (from O2) the CLI call it; ``LocalKriyaClient`` (kriya/client/local.py) is
the only implementation now, in-process over ``kriya.application`` services; a future ``RemoteKriyaClient`` implements the SAME Protocol
over a transport. Every operation takes a ``RequestContext`` first (``client.context(...)`` builds it), which carries the principal, the
workspace and the request identity: nothing behind the contract may infer them from process-global state.

Each service port below is typed parameter for parameter with the application service that implements it
(tests/contracts/test_kriya_client_contract.py compares the signatures). Refusals are ``ApplicationRefusal(reason_code)`` with codes from
``kriya.application.services.REFUSAL_CODES``, the KUP error vocabulary one to one; the launch decision keeps AUTHORITY's own
``ApprovalRefused`` (code, message) unchanged. The history and evidence ports name a published trace snapshot by its ``Snapshot`` value
(id, directory, manifest: plain data, STATE's ``kriya.control.history``), returned by ``history.snapshot`` (D2; it was a live reader object).

TEMPORARY local-only parameters. Some ports still take a mechanism or a live object that cannot cross a transport, because the domain
module that will own it does not exist yet. They are listed in ``LOCAL_ONLY_PARAMETERS`` with the slice that removes each (the contract
suite fails on any callable/object parameter that is not listed), so a RemoteKriyaClient's gap is explicit, not hidden:
(the folder's configuration resolved with the folder as working directory - ``load_in``, ``state`` - and the trust-file path
- ``trust_file`` - are gone since D3: the services resolve them through ``ConfigService.resolve(ctx)``; the approval writer ``grant`` is
gone since C1: the service reaches it through ``AuthorityPort``),
the toolchain probe (``tool_visibility``: L1 ``ExecutionPort``), the model-endpoint probe (``probe``: I2 ``InferenceRuntimePort.health``),
the run composition (``deps``/``artifacts`` of ``runs.start``: O2,
which moves ``kriya generate`` onto the client) and the resolved configuration object itself (``cfg``: re-tagged D3 -> O1, and O2 for
the run composition; MEASURED in D3: the KUP adapter answers one request with several service calls that share ONE per-request
configuration - history.list makes four - so a service resolving ``ctx``'s configuration per call would load it four times and could
see four different files; removing ``cfg`` needs the request-scoped resolution of the transport, which is O1's (and O2's for
``kriya generate``)).
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Protocol, Tuple, runtime_checkable

# PRD-001 (OI-47): every annotation resolves at runtime (typing.get_type_hints). The application's value types are named
# through the PEP 562 package itself: ``_application.<Name>`` imports that name's service module only when the
# annotation is evaluated, so importing the contract still imports no application service (a plain import of the 13
# names loads every service module: MEASURED +1114 modules, ~450 ms).
import kriya.application as _application
from kriya.config import AppConfig
from kriya.context import RequestContext


class ProjectsPort(Protocol):
    def status(self, ctx: "RequestContext", workspace: str) -> Dict[str, Any]: ...
    def active_run(self, ctx: "RequestContext", workspace: str) -> Optional[str]: ...
    def describe(self, ctx: "RequestContext", cfg: "AppConfig", requested: str, workspace: str) -> Dict[str, Any]: ...
    def create(self, ctx: "RequestContext", parent: str, name: Any) -> Dict[str, Any]: ...
    def initialize(self, ctx: "RequestContext", workspace: str) -> Dict[str, Any]: ...
    def recommendation(self, ctx: "RequestContext", workspace: Optional[str]) -> Dict[str, Any]: ...


class RunsPort(Protocol):
    def preflight(self, ctx: "RequestContext", cfg: "AppConfig", workspace: str, *, tool_visibility: "_application.ToolVisibility") -> Dict[str, Any]: ...
    def build_preflight(self, ctx: "RequestContext", workspace: str, cockpit_state_directory: Optional[str], *,
                        tool_visibility: "_application.ToolVisibility") -> Dict[str, Any]: ...
    def status(self, ctx: "RequestContext", cfg: "AppConfig", workspace: str, launch_id: str) -> Dict[str, Any]: ...
    def log(self, ctx: "RequestContext", cfg: "AppConfig", run_id: str, offset: int, limit: int) -> Dict[str, Any]: ...
    def start(self, ctx: "RequestContext", cfg: "AppConfig", artifacts: "_application.RunArtifacts", deps: "_application.RunServiceDeps") -> "_application.RunHandle": ...
    def mark_in_progress(self, ctx: "RequestContext", cfg: "AppConfig", run_id: Optional[str], goal: str) -> None: ...


class ReviewsPort(Protocol):
    def change_review(self, ctx: "RequestContext", workspace: str, launch_id: str, review_id: str) -> Dict[str, Any]: ...
    def runtime_command_review(self, ctx: "RequestContext", workspace: str, launch_id: str, review_id: str) -> Dict[str, Any]: ...


class ConfigurationPort(Protocol):
    def approval_status(self, ctx: "RequestContext", workspace: str) -> Dict[str, Any]: ...
    def approve(self, ctx: "RequestContext", reviewed: str) -> Dict[str, Any]: ...
    def document(self, ctx: "RequestContext", workspace: str) -> Dict[str, Any]: ...
    def update(self, ctx: "RequestContext", workspace: str, base_digest: str, *, changes: Optional[List[Dict[str, Any]]] = None,
               text: Optional[str] = None, validate_only: bool = False) -> Dict[str, Any]: ...
    def models(self, ctx: "RequestContext", workspace: str) -> Dict[str, Any]: ...


class ModelsPort(Protocol):
    def skills(self, ctx: "RequestContext", cfg: "AppConfig", workspace: str) -> Dict[str, Any]: ...
    def context(self, ctx: "RequestContext", cfg: "AppConfig", skills: Dict[str, Any]) -> Dict[str, Any]: ...
    def probe(self, ctx: "RequestContext", cfg: "AppConfig", *, probe: "_application.ProbeEndpoint", deadline_seconds: float,
              max_endpoints: int) -> Dict[str, Any]: ...


class SkillsPort(Protocol):
    def list(self, ctx: "RequestContext", cfg: "AppConfig", workspace: str) -> Dict[str, Any]: ...
    def describe(self, ctx: "RequestContext", cfg: "AppConfig", workspace: str, skill_id: str) -> Dict[str, Any]: ...


class ToolsPort(Protocol):
    def list(self, ctx: "RequestContext", cfg: "AppConfig", workspace: str) -> Dict[str, Any]: ...
    def describe(self, ctx: "RequestContext", cfg: "AppConfig", workspace: str, tool_id: str) -> Dict[str, Any]: ...
    def approval_state(self, ctx: "RequestContext", cfg: "AppConfig", workspace: str, tool_id: str) -> Dict[str, Any]: ...


class EvidencePort(Protocol):
    def location(self, ctx: "RequestContext", cfg: "AppConfig") -> "_application.EvidenceLocation": ...
    def manifest(self, ctx: "RequestContext", cfg: "AppConfig", asked: str, *, from_trace: bool,
                 snapshot: Optional["_application.Snapshot"]) -> Dict[str, Any]: ...
    def verify(self, ctx: "RequestContext", cfg: "AppConfig", run_id: Any) -> "_application.EvidenceAnswer": ...
    def records(self, ctx: "RequestContext", cfg: "AppConfig", run_id: str, *, filters: Dict[str, Any], limit: int,
                cursor_head: Optional[str], after_seq: int, max_page_bytes: int) -> "_application.RecordsPage": ...
    def content(self, ctx: "RequestContext", cfg: "AppConfig", run_id: str, *, seq: int, part: str, record_kind: str, content_class: str,
                max_bytes: int) -> "_application.EvidenceAnswer": ...
    def store_summary(self, ctx: "RequestContext", cfg: "AppConfig", run_id: str) -> Dict[str, Any]: ...


class HistoryPort(Protocol):
    def location(self, ctx: "RequestContext", cfg: "AppConfig") -> "_application.HistoryLocation": ...
    def snapshot(self, ctx: "RequestContext", cfg: "AppConfig", snapshot_id: str) -> "_application.Snapshot": ...
    def summary(self, ctx: "RequestContext", cfg: "AppConfig", snapshot: "_application.Snapshot") -> Dict[str, Any]: ...
    def acquire(self, ctx: "RequestContext", cfg: "AppConfig", *, workspace: Optional[str]) -> "_application.SnapshotAnswer": ...
    def snapshots(self, ctx: "RequestContext", cfg: "AppConfig", *, verify: bool) -> Dict[str, Any]: ...
    def verify_snapshot(self, ctx: "RequestContext", cfg: "AppConfig", snapshot_id: str) -> "_application.SnapshotAnswer": ...
    def prune(self, ctx: "RequestContext", cfg: "AppConfig", *, keep: int) -> Dict[str, Any]: ...
    def list(self, ctx: "RequestContext", cfg: "AppConfig", snapshot: "_application.Snapshot", *, limit: Optional[int],
             cursor: Optional[str]) -> Dict[str, Any]: ...
    def list_in_workspace(self, ctx: "RequestContext", cfg: "AppConfig", snapshot: "_application.Snapshot", *, limit: int, cursor: Optional[str],
                          workspace: str) -> Dict[str, Any]: ...
    def detail(self, ctx: "RequestContext", cfg: "AppConfig", snapshot: "_application.Snapshot", run_id: str) -> Dict[str, Any]: ...
    def prompt(self, ctx: "RequestContext", cfg: "AppConfig", snapshot: "_application.Snapshot", run_id: str) -> Dict[str, Any]: ...


class HealthPort(Protocol):
    def capabilities(self, ctx: "RequestContext", cfg: Optional["AppConfig"] = None) -> "_application.Capabilities": ...


class MemoryPort(Protocol):
    def view(self, ctx: "RequestContext", workspace: str) -> Dict[str, Any]: ...
    def reference(self, ctx: "RequestContext", workspace: str) -> Dict[str, Any]: ...
    def record(self, ctx: "RequestContext", workspace: str, run_id: str, request: Dict[str, Any]) -> Dict[str, Any]: ...


class MultiRepositoryPort(Protocol):
    def list(self, ctx: "RequestContext") -> Dict[str, Any]: ...
    def status(self, ctx: "RequestContext", mr_id: str) -> Dict[str, Any]: ...


PORTS: Mapping[str, type] = {
    "projects": ProjectsPort, "runs": RunsPort, "reviews": ReviewsPort, "configuration": ConfigurationPort,
    "models": ModelsPort, "skills": SkillsPort, "tools": ToolsPort, "evidence": EvidencePort, "history": HistoryPort, "health": HealthPort,
    "memory": MemoryPort, "mr": MultiRepositoryPort,
}

# (port, method, parameter) -> the slice that replaces it with a transportable value. Closed: the contract suite fails on an unlisted
# mechanism/object parameter and on a listed one that no longer exists.
LOCAL_ONLY_PARAMETERS: Mapping[Tuple[str, str, str], str] = {
    ("runs", "start", "cfg"): "O2", ("runs", "mark_in_progress", "cfg"): "O2",
    **{(port, method, "cfg"): "O1" for port, methods in (
        ("projects", ("describe",)), ("runs", ("preflight", "status", "log")),
        ("models", ("skills", "context", "probe")), ("skills", ("list", "describe")), ("tools", ("list", "describe", "approval_state")),
        ("evidence", ("location", "manifest", "verify", "records", "content", "store_summary")),
        ("history", ("location", "snapshot", "summary", "acquire", "snapshots", "verify_snapshot", "prune", "list", "list_in_workspace",
                     "detail", "prompt")), ("health", ("capabilities",))) for method in methods},
    ("runs", "preflight", "tool_visibility"): "L1", ("runs", "build_preflight", "tool_visibility"): "L1",
    ("runs", "start", "artifacts"): "O2", ("runs", "start", "deps"): "O2",
    ("models", "probe", "probe"): "I2",
}


@runtime_checkable
class KriyaClient(Protocol):
    """The services of Kriya as one client (MODULE-CONTRACTS §16)."""

    projects: ProjectsPort
    runs: RunsPort
    reviews: ReviewsPort
    configuration: ConfigurationPort
    models: ModelsPort
    skills: SkillsPort
    tools: ToolsPort
    evidence: EvidencePort
    history: HistoryPort
    health: HealthPort
    memory: MemoryPort
    mr: MultiRepositoryPort

    def context(self, *, workspace_root: Optional[str], request_id: Optional[str] = None) -> "RequestContext": ...


__all__ = ["ConfigurationPort", "EvidencePort", "HealthPort", "HistoryPort", "KriyaClient", "LOCAL_ONLY_PARAMETERS",
           "MemoryPort", "ModelsPort", "MultiRepositoryPort", "PORTS", "ProjectsPort", "ReviewsPort", "RunsPort", "SkillsPort", "ToolsPort"]

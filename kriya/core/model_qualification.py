"""PRD-014: exact local model runtime qualification.

A qualification record is evidence that ONE exact runtime (a PRD-013
``ModelRuntimeFingerprint`` digest), called with ONE set of inference
settings (``kriya/core/inference_settings.py``: temperature, reasoning flag,
reasoning_effort, sampling options and every other ``extra_body`` field
except the per-call ``num_ctx``), passed the protocol cases Kriya uses with
it, under one Kriya protocol-adapter version and one qualification policy
version. It is never inferred from a model's name or benchmark reputation.
Records are keyed by the qualification identity (runtime digest + settings
digest, MODEL-QUAL-IDENTITY-001), so a record qualified with
``reasoning_effort: none`` never qualifies the same runtime called without it.

Functional evidence (every case but ``ENVIRONMENT_DEPENDENT_CAPABILITIES``)
belongs to the runtime + settings. Capacity evidence (``context_capacity``)
also depends on the machine serving the runtime, so a record keeps it per
execution-environment digest (``environment_evidence``,
kriya/core/execution_environment.py) and it counts only in that exact
environment: a 64K FAIL on one machine never blocks, and a 64K PASS on
another never qualifies, a different one. Re-qualifying in a new environment
adds its evidence next to the others'.

- Every case yields PASS, FAIL or UNAVAILABLE with its evidence. UNAVAILABLE
  is never PASS.
- A runtime that is not ``exact`` (artifact digest and provider version
  known) cannot be qualified at all.
- A record is STALE when the runtime fingerprint, the inference settings,
  the protocol adapter version or the policy version differs from the
  current one; a stale record qualifies nothing and its measured limits are
  not used. A policy-/2 record (keyed by the runtime digest alone, from
  before inference settings were part of the identity) is still found and
  reported STALE, never MISSING, and is never silently reinterpreted.
- Records live OUTSIDE any workspace (``~/.kriya/qualifications`` by
  default, ``KRIYA_QUALIFICATION_HOME`` to override), like SEC-009 and
  TOOL-002 approvals, so a repository can never ship its own qualification.
- Production roles require the capabilities Kriya will actually use with
  them (``required_capabilities``); ``kriya doctor --production`` blocks a
  role whose exact runtime lacks a current PASS for any of them.

- A larger context window (PRD-016 adaptive budget tier) is a different
  runtime input, so a different fingerprint: ``kriya model qualify
  --context-window N`` qualifies it, and it counts as a qualified tier only
  when that record is current and passes ``context_capacity`` (a real
  near-window request whose first and last markers both survive) plus
  every case the model's roles require.

Offline fixture conformance (``model_capabilities.validate_tool_call_sample``
and the fixture tests of this module's evaluators) stays separate from live
qualification, which only ``run_qualification`` against a real endpoint
produces.
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import inspect
import json
import math
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from kriya.config.config import ModelQualificationConfig
from kriya.config.environment import Environment
from kriya.config.environment import qualification_home as environment_qualification_home
from kriya.core.execution_environment import (
    ENVIRONMENT_DEPENDENT_CAPABILITIES,
    ExecutionEnvironment,
    environment_for_fingerprint,
)
from kriya.core.file_stamp import FileStamp, file_stamp, unchanged_since
from kriya.core.inference_runtime import ChatRequest, runtime_adapter, runtime_for_binding
from kriya.core.inference_settings import InferenceSettings, qualification_identity
from kriya.core.model_admission import ADMISSION_SCHEMA, MODEL_BINDING_INCOMPATIBLE, MODEL_BINDING_NOT_QUALIFIED
from kriya.core.model_admission import ModelAdmissionError as ModelAdmissionError  # re-export: the callers of admit_run
from kriya.core.model_admission import enforced as admission_enforced
from kriya.core.model_admission import mode as admission_mode
from kriya.core.model_admission import qualification_required as qualification_required
from kriya.core.model_runtime import MODEL_PROTOCOL_ADAPTER_VERSION, ModelRuntimeFingerprint
from kriya.core.provider_contract import (
    DEFAULT_BYTES_PER_TOKEN_CEILING,
    PROVIDER_PROMPT_TRUNCATED,
    QUALIFICATION_IDENTITY_UNVERIFIED,
    RUNTIME_CONTEXT_IDENTITY_MISMATCH,
    SERVED_CONTEXT_BELOW_REQUESTED,
    ProviderContractError,
    budget_window,
    consumption_bytes,
)
from kriya.core.qualification_identity import (
    AFTER_CASE,
    ARTIFACT_CHANGED,
    BEFORE_CASE,
    CLOSE,
    START,
    IdentityObserver,
    QualificationIdentityGuard,
)
from kriya.foundation.redaction import safe_endpoint
from kriya.platform.filesystem_semantics import PathRelation, path_relation

# /3 (MODEL-QUAL-IDENTITY-001): records are keyed by runtime + inference
# settings; every /2 record is STALE and must be re-qualified.
# /4 (PROVIDER-CONTRACT-001): a record binds the EFFECTIVE inference
# identity - qualification refuses a binding whose settings the provider
# cannot be shown to apply (QUALIFICATION_IDENTITY_UNVERIFIED), the capacity
# case goes through the adapter's request plan and checks the served window,
# and the tokenizer case measures the prompt-consumption ceiling. Every /3
# record is STALE (its identity was desired, not proven).
# /5 (FILE-INTEGRITY-CONTRACT-001): the full_file_raw_content and
# anchored_edit_protocol cases judge the response through the strict
# protocol parser and the complete-line edit engine (no payload sanitizer,
# no substring/whitespace-collapsing anchors). A /4 PASS was judged under the
# old parsing, so every /4 record is STALE.
# /6 (FILE-INTEGRITY-CONTRACT-001 closure): a record binds the model-facing
# Developer response protocol identity (strict_legacy_v1 | kriya_sentinel_v3 - v1 until W3-4 added the REDIRECT line, v2 until
# EMPTY-FILE-CONTRACT-001 added the FILE note's empty-file clause; v1 and v2 records are STALE -,
# in the policy digest and the record), and both protocol cases run the
# configured protocol (full-file content now carries a fenced docstring
# example). Every /5 record is STALE.
# /7 (FILE-INTEGRITY-CONTRACT-001 closure): full_file_raw_content measures
# ONE capability - protocol/payload fidelity. The /6 case also required the
# model to INVENT a fenced docstring example, confounding instruction-
# following with fidelity (measured: both pinned models omit an invented
# docstring fence under both protocols, 0/8, while supplied fence content is
# preserved 8/8). The prompt now supplies the exact fence-bearing file and
# the case requires it back byte for byte through the configured protocol.
# /6 records stay as historical evidence (qwen3.6's /6 NOT_QUALIFIED
# included) and are STALE under /7. A qualification case tests one named
# capability; protocol fidelity never depends on model creativity.
# /8 (PROVIDER-CONTRACT-001A): every role requires over_context_refusal -
# a prompt larger than the served window must be REFUSED by the provider
# with a typed PROVIDER_PROMPT_TRUNCATED (and its exact count, when it
# reports one), never answered from a silently truncated prompt (measured on
# Ollama 0.34.4 /v1: every over-window prompt is answered from window/2+2
# tokens; the native API with truncate:false refuses). Every /7 record is
# STALE; /7 records stay as historical evidence.
# /9 (W4, ATTRIBUTION-SELF-DIAGNOSIS-MENTION-001 closure): the structured
# Developer protocol gained the explicit REDIRECT line (kriya_sentinel_v2), and
# no case measured whether an exact runtime can emit it. ``structured_redirect``
# is INFORMATIONAL: it is in no role's requirement set, so a model that fails
# it stays as qualified as before and Kriya's safety behaviour (the
# deterministic locator, INVALID_EDIT_PROTOCOL for a malformed explicit line) is
# unchanged; the record states whether the capability was DEMONSTRATED. Every
# /8 record is STALE; /8 records stay as historical evidence.
# /10 (PLANNER-SCHEMA-CONSTRAINED-OUTPUT-001, owner ruling 2026-11-18): the enforce Planner now sends its canonical
# output schema as the response schema to a runtime that constrains output at decode time (MEASURED, Stage B run
# 20261118T085918-19ebb3f8: under plain JSON mode the qualified primary answered ``execution_method: "verification"``
# three times, twice after the exact validation error). No case measured whether an exact runtime really ENFORCES a
# schema. ``schema_constrained_json`` does: it asks for a value outside a closed set and passes only when the answer
# stays inside it. Required for the planner role on a runtime that declares ``json_schema_output`` (the only place
# the Planner sends a schema), UNAVAILABLE elsewhere. Every /9 record is STALE; /9 records stay as historical
# evidence.
QUALIFICATION_POLICY_VERSION = "kriya-qualification/10"
QUALIFICATION_SCHEMA_VERSION = 2
QUALIFICATION_HOME_ENV = "KRIYA_QUALIFICATION_HOME"

PASS, FAIL, UNAVAILABLE = "PASS", "FAIL", "UNAVAILABLE"

QUALIFIED = "QUALIFIED"
NOT_QUALIFIED = "NOT_QUALIFIED"
STALE = "STALE"
MISSING = "MISSING"
NOT_EXACT = "RUNTIME_NOT_EXACT"

# QUAL-CONFIG-001: the qualification policy (per-case budgets, capacity
# probe bounds, timing bounds, measurement margins) is configuration
# (``model_qualification``, kriya/config/config.py); this module holds the
# mechanics. A record carries the effective policy and its digest, and a
# record made under another policy is STALE.
QUALIFICATION_POLICY_SCHEMA = "kriya-qualification-policy/1"
POLICY_DIGEST_FIELD = "qualification_policy_digest"
# Records written before QUAL-CONFIG-001 carry no policy digest. Every
# kriya-qualification/3 record was produced with the literals that are now
# the defaults (unchanged in git from the /3 bump at 6c163f2 to the change
# that externalized them), so such a record stands for exactly this digest,
# pinned here and checked against an explicit table of those literals in
# tests/test_qual_config_001.py. It never follows later default changes.
LEGACY_V3_POLICY_DIGEST = "sha256:d9ba816202804271520609d7af0eecc30d9a987b99d8f76467830c7ae8ad5e09"


def qualification_policy_of(config: Any) -> ModelQualificationConfig:
    """The effective qualification policy of ``config`` (defaults when it has none)."""
    policy = getattr(config, "model_qualification", None) if config is not None else None
    return policy if isinstance(policy, ModelQualificationConfig) else ModelQualificationConfig()


def qualification_policy_digest(policy: ModelQualificationConfig, response_protocol: Optional[str] = None) -> str:
    """Digest of the values in effect. An unset optional knob (None) is left
    out, so adding a new, off-by-default knob to the schema does not change
    the identity of any existing policy (or stale its records).
    ``response_protocol``: the Developer response protocol identity the
    protocol cases ran (FILE-INTEGRITY-CONTRACT-001); a record under another
    protocol is STALE."""
    payload: Dict[str, Any] = {"schema": QUALIFICATION_POLICY_SCHEMA,
                               "policy": policy.model_dump(mode="json", exclude_none=True)}
    if response_protocol is not None:
        payload["developer_response_protocol"] = response_protocol
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def policy_digest_for(config: Any) -> str:
    """The digest a record must carry to count under ``config``: its
    qualification policy and its Developer response protocol identity."""
    from kriya.agents.response_protocol import response_protocol_identity

    return qualification_policy_digest(qualification_policy_of(config), response_protocol_identity(config))


def record_policy_digest(record: Dict[str, Any]) -> str:
    return record.get(POLICY_DIGEST_FIELD) or LEGACY_V3_POLICY_DIGEST


def _current_policy_digest(policy_digest: Optional[str]) -> str:
    return policy_digest or policy_digest_for(None)

CAPABILITIES: Tuple[str, ...] = (
    "plain_completion",
    "finish_reason_stop",
    "structured_json",
    "schema_constrained_json",
    "multiline_json",
    "native_tool_calls",
    "multiple_tool_calls",
    "tool_argument_integrity",
    "streaming_assembly",
    "output_truncation",
    "reasoning_behavior",
    "full_file_raw_content",
    "anchored_edit_protocol",
    "structured_redirect",
    "malformed_output_recovery",
    "timeout_semantics",
    "cancellation_semantics",
    "endpoint_error_semantics",
    "endpoint_restart_semantics",
    "tokenizer_measurement",
    "context_capacity",
    "over_context_refusal",
)

# A larger context tier additionally needs a passing near-window probe.
CONTEXT_TIER_REQUIREMENTS: Tuple[str, ...] = ("context_capacity",)

_BASE_REQUIREMENTS = ("plain_completion", "finish_reason_stop", "output_truncation", "reasoning_behavior",
                      "endpoint_error_semantics", "over_context_refusal")
_ROLE_REQUIREMENTS: Dict[str, Tuple[str, ...]] = {
    "developer": ("full_file_raw_content", "anchored_edit_protocol", "malformed_output_recovery"),
    "planner": ("malformed_output_recovery",),
    "architect": (),
    "reviewer": (),
    "run_verifier": (),
    "skill_gap": (),
    "spec_compliance": (),
}
ROLES: Tuple[str, ...] = tuple(_ROLE_REQUIREMENTS)


class QualificationError(RuntimeError):
    pass


class QualificationPathInsideWorkspaceError(QualificationError):
    pass


class QualificationArtifactChangedError(QualificationError):
    """QUALIFICATION-ARTIFACT-STABILITY-001: the served runtime identity
    changed while the run was alive. The run is invalid, no record is
    written; ``diagnostic`` holds the baseline, every identity observation
    and the cases whose evidence had been attributed before the change."""

    def __init__(self, model: str, evidence: Dict[str, Any]) -> None:
        change = evidence.get("change") or {}
        self.diagnostic = {"status": ARTIFACT_CHANGED, "model": model, "identity_stability": evidence}
        where = change.get("boundary")
        if change.get("capability"):
            where = f"{where} {change['capability']}"
        completed = len(change.get("cases_completed") or ())
        super().__init__(
            f"{ARTIFACT_CHANGED}: {model!r} cannot be qualified - the served runtime identity changed during "
            f"qualification (baseline {change.get('baseline_digest')}, observed {change.get('observed_digest')} "
            f"at {where}; {completed} case(s) had passed under the baseline). No qualification record was "
            "written; re-qualify once the artifact is stable."
        )


@dataclass
class CaseResult:
    capability: str
    status: str
    evidence: Dict[str, Any] = field(default_factory=dict)
    measured: Dict[str, Any] = field(default_factory=dict)
    elapsed_seconds: float = 0.0


def runtime_constrains_json_schema(config: Any, model: str) -> bool:
    """Whether the inference runtime ``model``'s binding selects under ``config`` declares decode-time JSON-schema
    enforcement (``RuntimeCapabilities.json_schema_output``) - the same fact ``LLMClient.constrains_json_schema``
    answers at dispatch, read from configuration alone. A model with no binding resolves to the default runtime."""
    from kriya.core.inference_runtime import runtime_for_binding
    from kriya.core.model_runtime import binding_object

    return bool(runtime_for_binding(binding_object(config, model)).capabilities.json_schema_output)


def required_capabilities(config: Any, role: str, model: str) -> Tuple[str, ...]:
    """What Kriya will use with ``model`` in ``role``: the base protocol
    cases, the role's own, and every protocol the resolved capability
    profile enables (native tools, JSON mode, multi-line JSON, streaming)."""
    from kriya.core.model_capabilities import capabilities_for_model

    caps = capabilities_for_model(config, model)
    required = list(_BASE_REQUIREMENTS) + list(_ROLE_REQUIREMENTS.get(role, ()))
    if caps.native_tool_calls:
        required += ["native_tool_calls", "multiple_tool_calls", "tool_argument_integrity"]
    if caps.json_mode:
        required.append("structured_json")
    if role == "planner" and runtime_constrains_json_schema(config, model):
        required.append("schema_constrained_json")   # /10: the Planner sends its canonical schema exactly where this is true
    if caps.reliable_multiline_json:
        required.append("multiline_json")
    if caps.streaming:
        required.append("streaming_assembly")
    return tuple(dict.fromkeys(required))


def role_models(config: Any) -> Dict[str, List[str]]:
    """Every model a production role can call: its own binding (agent_llms
    or the primary llm) and its escalation chain. The Developer uses the
    primary llm and the top-level llm_chain."""
    result: Dict[str, List[str]] = {"developer": [config.llm.model, *[c.model for c in config.llm_chain]]}
    for role in ROLES:
        if role == "developer":
            continue
        role_cfg = getattr(config.agent_llms, role, None)
        primary = role_cfg.llm.model if role_cfg is not None and role_cfg.llm is not None else config.llm.model
        chain = [c.model for c in role_cfg.llm_chain] if role_cfg is not None else []
        result[role] = [primary, *chain]
    return {role: list(dict.fromkeys(models)) for role, models in result.items()}


def context_tier_requirements(config: Any, model: str) -> Tuple[str, ...]:
    """What a larger context tier of ``model`` must pass: every case any role
    that calls ``model`` requires, plus the near-window capacity probe."""
    required: List[str] = []
    for role, models in role_models(config).items():
        if any(m.casefold() == model.casefold() for m in models):
            required.extend(required_capabilities(config, role, model))
    if not required:
        required.extend(_BASE_REQUIREMENTS)
    return tuple(dict.fromkeys([*required, *CONTEXT_TIER_REQUIREMENTS]))


# INF-001: qualification is looked up on every model call (measured limits,
# context tiers). A record file is re-read and re-parsed unless its stat
# proves it unchanged (kriya/core/file_stamp.py: settled when cached, same
# mtime/size/inode) - never stale, never parsed twice while unchanged.
# Cached records are shared: callers treat them as read-only.
_RECORD_CACHE: Dict[str, Tuple[FileStamp, Optional[Dict[str, Any]]]] = {}
_RECORD_CACHE_LOCK = threading.Lock()


def _cached_record_file(path: str) -> Optional[Dict[str, Any]]:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    with _RECORD_CACHE_LOCK:
        hit = _RECORD_CACHE.get(path)
    # FILE-STAMP-RACY-CACHE-001: trusted only if the record had settled
    # when it was cached (a same-tick, same-size rewrite keeps the mtime).
    if hit is not None and unchanged_since(hit[0], stat):
        return hit[1]
    stamp = file_stamp(stat)
    try:
        with open(path, encoding="utf-8") as stream:
            record = json.load(stream)
    except (OSError, ValueError):
        record = None
    record = record if isinstance(record, dict) else None
    with _RECORD_CACHE_LOCK:
        _RECORD_CACHE[path] = (stamp, record)
    return record


def _stored_records() -> Tuple[Dict[str, Any], ...]:
    home = qualification_home()
    try:
        names = sorted(os.listdir(home))
    except OSError:
        return ()
    return tuple(
        record for name in names if name.endswith(".json")
        and (record := _cached_record_file(os.path.join(home, name))) is not None
    )


def recorded_context_sizes(fingerprint: ModelRuntimeFingerprint, settings: InferenceSettings) -> List[int]:
    """Context windows other than ``fingerprint``'s own that have a
    qualification record for the same served artifact at the same endpoint
    under the same inference settings (candidates only: each is re-verified
    against its own current fingerprint before use)."""
    sizes = set()
    for record in _stored_records():
        recorded = record.get("fingerprint") if isinstance(record.get("fingerprint"), dict) else {}
        size = recorded.get("configured_context_window")
        if (isinstance(size, int) and size != fingerprint.configured_context_window
                and record.get("inference_settings_digest") == settings.digest
                and recorded.get("artifact_digest") == fingerprint.artifact_digest
                and recorded.get("endpoint") == fingerprint.endpoint
                and str(recorded.get("alias", "")).casefold() == fingerprint.alias.casefold()):
            sizes.add(size)
    return sorted(sizes)


def runtime_has_records(runtime_digest: str) -> bool:
    """Whether any qualification record, under any inference settings or
    policy version, exists for this exact runtime. An operator-declared tier
    stands in for qualification only while there is no such data at all."""
    return any(record.get("fingerprint_digest") == runtime_digest for record in _stored_records())


@dataclass(frozen=True)
class ContextTierOffer:
    """PRD-016: the larger context windows a request to one runtime may be
    sent with, the hard context ceiling, why anything was excluded, and the
    evidence of each considered size (bound into the resume fingerprint)."""
    tiers: Tuple[Any, ...]
    ceiling: Optional[int]
    note: str
    evidence: Tuple[Dict[str, Any], ...] = ()


def offered_context_tiers(config: Any, model: str, fingerprint: ModelRuntimeFingerprint, policy: Any, *,
                          base_url: str, api_key: str, settings: InferenceSettings) -> ContextTierOffer:
    """A tier is offered when this exact runtime at that num_ctx, called with
    ``settings``, has a current qualification record passing every case the
    model's roles need plus context_capacity, or - while no qualification
    data exists for that runtime at all, under any settings or policy - when
    the operator declared it safe; a NOT_QUALIFIED or STALE record, or a
    record under other inference settings, overrides a declaration. Never above the policy ceiling or the model's
    trained length. The window can only be chosen per request on an exact
    runtime whose adapter takes it per request
    (``model_runtime.supports_per_request_context_window``); anywhere else
    the adaptive policy behaves like strict and says so."""
    from kriya.core.inference_runtime import runtime_for_binding
    from kriya.core.model_runtime import _binding_for, resolve_model_runtime, supports_per_request_context_window
    from kriya.core.token_budget import (
        POLICY_ADAPTIVE,
        TIER_SOURCE_OPERATOR_DECLARED,
        TIER_SOURCE_QUALIFICATION_RECORD,
        ContextTier,
    )

    limits = [value for value in (policy.max_context_tokens, fingerprint.model_context_length) if value]
    ceiling = min(limits) if limits else None
    if policy.mode != POLICY_ADAPTIVE:
        return ContextTierOffer((), ceiling, "strict policy: the preferred window is the limit")
    declared = set(policy.declared_safe_context_tiers)
    sizes = set(declared)
    if fingerprint.exact:
        sizes |= set(recorded_context_sizes(fingerprint, settings))
    if not sizes:
        return ContextTierOffer((), ceiling, "")
    runtime = runtime_for_binding(_binding_for(config, model))
    if not supports_per_request_context_window(fingerprint, runtime):
        return ContextTierOffer((), ceiling, "no larger tier: the context window can only be chosen per request "
                                             "on an exact runtime whose adapter takes it per request")
    preferred = fingerprint.effective_context_window or 0
    tiers, notes, evidence = [], [], []
    for size in sorted(sizes):
        if size <= preferred:
            continue
        if ceiling is not None and size > ceiling:
            notes.append(f"{size}: above the ceiling {ceiling}")
            evidence.append({"tokens": size, "status": "above_ceiling"})
            continue
        tier_runtime = resolve_model_runtime(
            base_url=base_url, model=model, api_key=api_key, egress_policy=config.autonomy.egress_policy,
            configured_context=size, kriya_protocol=fingerprint.kriya_protocol, config=config, runtime=runtime,
        )
        assessment = assess(tier_runtime, context_tier_requirements(config, model), settings=settings,
                            policy_digest=policy_digest_for(config))
        source = None
        if assessment.status == QUALIFIED:
            source = TIER_SOURCE_QUALIFICATION_RECORD
        elif (assessment.status == MISSING and size in declared
              and getattr(config, "runtime_profile", None) == "production"):
            # C-09 (S1, ruling 7): a tier is a different exact runtime; a
            # production run dispatches it only on a qualification record,
            # never on an operator's declaration.
            notes.append(f"{size}: {MISSING} (the production runtime profile requires a qualification record; "
                         "an operator-declared tier is not admitted)")
        elif assessment.status == MISSING and size in declared and not runtime_has_records(tier_runtime.digest):
            source = TIER_SOURCE_OPERATOR_DECLARED
        elif assessment.status == MISSING and size in declared:
            notes.append(f"{size}: {MISSING} for these inference settings (qualified under other settings)")
        else:
            notes.append(f"{size}: {assessment.status}")
        if source:
            tiers.append(ContextTier(size, source))
        evidence.append({"tokens": size, "status": assessment.status, "source": source,
                         "runtime_fingerprint": tier_runtime.digest if tier_runtime.exact else None})
    return ContextTierOffer(tuple(tiers), ceiling, "; ".join(notes), tuple(evidence))


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------

def qualification_home(environment: Optional[Environment] = None) -> str:
    return os.path.realpath(environment_qualification_home(environment))  # KRIYA_QUALIFICATION_HOME (~ expanded), else ~/.kriya/qualifications


def _refuse_inside_workspace(path: str, workspace_root: Optional[str]) -> None:
    if not workspace_root:
        return
    # PLAT-002: filesystem identity, fail closed (see authority_approval).
    if path_relation(workspace_root, path) is not PathRelation.OUTSIDE:
        raise QualificationPathInsideWorkspaceError(
            f"qualification store {path!r} resolves inside the workspace {workspace_root!r}; a qualification "
            "must live outside anything a repository can populate."
        )


def record_path(record_key: str, workspace_root: Optional[str] = None) -> str:
    """``<home>/<key>.json``; the key is a qualification identity (or, for a
    policy-/2 record, the runtime digest it was keyed by)."""
    home = qualification_home()
    _refuse_inside_workspace(home, workspace_root)
    return os.path.join(home, f"{record_key}.json")


def _same_qualified_identity(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return record_policy_digest(a) == record_policy_digest(b) and all(a.get(key) == b.get(key) for key in (
        "qualification_identity", "fingerprint_digest", "inference_settings_digest", "adapter_version",
        "policy_version", "schema_version"))


def save_record(record: Dict[str, Any], workspace_root: Optional[str] = None) -> str:
    """Save ``record``. Capacity evidence other execution environments
    recorded for the same identity (and policy) is kept alongside it."""
    path = record_path(record["qualification_identity"], workspace_root)
    existing = _read_record(record["qualification_identity"], workspace_root)
    if existing is not None and _same_qualified_identity(existing, record):
        merged = dict(existing.get("environment_evidence") or {})
        merged.update(record.get("environment_evidence") or {})
        record = {**record, "environment_evidence": merged}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump(record, stream, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return path


def _read_record(record_key: str, workspace_root: Optional[str]) -> Optional[Dict[str, Any]]:
    try:
        path = record_path(record_key, workspace_root)
    except QualificationPathInsideWorkspaceError:
        return None
    return _cached_record_file(path)


def load_record(runtime_digest: str, settings: InferenceSettings,
                workspace_root: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The record for this runtime under these inference settings; else a
    policy-/2 record keyed by the runtime digest alone (which is STALE)."""
    return (_read_record(qualification_identity(runtime_digest, settings), workspace_root)
            or _read_record(runtime_digest, workspace_root))


# --------------------------------------------------------------------------
# Assessment
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class QualificationAssessment:
    status: str
    fingerprint_digest: Optional[str]
    missing: Tuple[str, ...] = ()
    failed: Tuple[str, ...] = ()
    reasons: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def record_is_current(record: Optional[Dict[str, Any]], fingerprint: ModelRuntimeFingerprint,
                      settings: InferenceSettings, *, policy_digest: Optional[str] = None) -> Tuple[bool, List[str]]:
    """``policy_digest``: the effective qualification policy's
    (``policy_digest_for(config)``); None is the default policy."""
    if record is None:
        return False, ["no qualification record for this exact runtime and inference settings"]
    reasons = []
    if record.get("fingerprint_digest") != fingerprint.digest:
        reasons.append("the runtime fingerprint changed since qualification")
    if record.get("inference_settings_digest") != settings.digest:
        reasons.append(
            "the inference settings differ from the qualified ones"
            if record.get("inference_settings_digest")
            else "the record predates inference-settings identity (re-qualify)"
        )
    if record.get("adapter_version") != MODEL_PROTOCOL_ADAPTER_VERSION:
        reasons.append(
            f"the Kriya protocol adapter changed ({record.get('adapter_version')} -> {MODEL_PROTOCOL_ADAPTER_VERSION})"
        )
    if record.get("policy_version") != QUALIFICATION_POLICY_VERSION:
        reasons.append(
            f"the qualification policy changed ({record.get('policy_version')} -> {QUALIFICATION_POLICY_VERSION})"
        )
    if record.get("schema_version") != QUALIFICATION_SCHEMA_VERSION:
        reasons.append("the qualification record schema changed")
    stability = record.get("identity_stability")
    if isinstance(stability, dict) and stability.get("stable") is not True:
        # QUALIFICATION-ARTIFACT-STABILITY-001: identity evidence is present
        # and does not vouch for the run (never written by Kriya; fails closed).
        reasons.append("the runtime identity was not stable for the whole qualification run")
    wanted = _current_policy_digest(policy_digest)
    if record_policy_digest(record) != wanted:
        reasons.append(
            f"the qualification policy settings changed (model_qualification {record_policy_digest(record)[:19]} "
            f"-> {wanted[:19]})"
        )
    return not reasons, reasons


def environment_case_statuses(record: Dict[str, Any], environment: ExecutionEnvironment) -> Dict[str, Any]:
    """The environment-dependent case statuses ``record`` holds for exactly
    ``environment`` ({} unless it is exact and was evaluated there)."""
    if not environment.exact:
        return {}
    entry = (record.get("environment_evidence") or {}).get(environment.digest) or {}
    return {case.get("capability"): case.get("status") for case in entry.get("cases", [])
            if case.get("capability") in ENVIRONMENT_DEPENDENT_CAPABILITIES}


def assess(fingerprint: ModelRuntimeFingerprint, required: Iterable[str], *, settings: InferenceSettings,
           record: Optional[Dict[str, Any]] = None, workspace_root: Optional[str] = None,
           environment: Optional[ExecutionEnvironment] = None,
           policy_digest: Optional[str] = None) -> QualificationAssessment:
    """``policy_digest``: the effective qualification policy's
    (``policy_digest_for(config)``; every production caller passes it,
    tests/test_qual_config_001.py); a record made under another policy is
    STALE. ``settings``: what the role sends this runtime
    (``inference_settings.role_inference_settings``); a record qualified
    under other settings does not count. ``environment`` (default: the one
    serving the runtime's endpoint) selects the capacity evidence that
    counts; evidence from any other environment never does."""
    required = tuple(required)
    if not fingerprint.exact:
        return QualificationAssessment(
            NOT_EXACT, None, required, (),
            (f"runtime identity is not exact (missing {', '.join(fingerprint.missing_components) or 'components'})",),
        )
    if record is None:
        record = load_record(fingerprint.digest, settings, workspace_root)
    if record is None:
        return QualificationAssessment(MISSING, fingerprint.digest, required, (),
                                       ("no qualification record for this exact runtime and inference settings",))
    current, reasons = record_is_current(record, fingerprint, settings, policy_digest=policy_digest)
    if not current:
        return QualificationAssessment(STALE, fingerprint.digest, required, (), tuple(reasons))
    statuses = {case.get("capability"): case.get("status") for case in record.get("cases", [])
                if case.get("capability") not in ENVIRONMENT_DEPENDENT_CAPABILITIES}
    evidence_of = {case.get("capability"): case.get("evidence") or {} for case in record.get("cases", [])}
    environment = environment if environment is not None else environment_for_fingerprint(fingerprint)
    statuses.update(environment_case_statuses(record, environment))
    failed = tuple(cap for cap in required if statuses.get(cap) == FAIL)
    missing = tuple(cap for cap in required if statuses.get(cap) not in (PASS, FAIL))

    def missing_reason(cap: str) -> str:
        if statuses.get(cap):
            return f"{cap}: {statuses[cap]}"
        if cap in ENVIRONMENT_DEPENDENT_CAPABILITIES:
            where = ("the execution environment is not observable" if not environment.exact
                     else f"not evaluated in this execution environment ({environment.digest[:19]})")
            return f"{cap}: {where}"
        return f"{cap}: not run"

    if failed or missing:
        return QualificationAssessment(
            NOT_QUALIFIED, fingerprint.digest, missing, failed,
            tuple([f"{cap}: FAIL" + (f" ({over_context_explanation(evidence_of.get(cap) or {})})"
                                    if cap == "over_context_refusal" else "")
                   for cap in failed] + [missing_reason(cap) for cap in missing]),
        )
    return QualificationAssessment(QUALIFIED, fingerprint.digest)


# --------------------------------------------------------------------------
# MODEL-QUALIFICATION-ADVISORY-001 (owner GO 2026-12-12): what admission does
# with an assessment. Qualification is a capability and reliability report for
# ordinary development; a binding is refused only on what makes the run
# technically impossible or unsafe. Every refusal-worthy fact is evidence about
# this exact identity, never a model name.
# --------------------------------------------------------------------------
ADMISSION_ADMITTED, ADMISSION_CAUTION, ADMISSION_BLOCKED = "admitted", "caution", "blocked"
# Cases that test how the provider behaves at the edges Kriya guards itself at the operation boundary: an over-window
# prompt (Kriya's own budget never sends one, and check_prompt_consumption refuses a truncated one per request), endpoint
# errors, restarts, timeouts and cancellation (typed transport refusals), and recovery of malformed output (the parser
# still rejects what it cannot recover). Their FAIL is a caution. Every other failed case (completion, finish reasons,
# output truncation, JSON, tool calls, streaming, the edit protocols, reasoning hygiene) is an operation the run performs
# on every call, so its FAIL under this exact identity refuses: fail closed for any case not listed here.
DEFENSIVE_CAPABILITIES = frozenset({
    "over_context_refusal", "endpoint_error_semantics", "endpoint_restart_semantics", "timeout_semantics",
    "cancellation_semantics", "malformed_output_recovery", "structured_redirect",
})
# The model server's own capability list (Ollama /api/show "capabilities", ModelRuntimeFingerprint.served_capabilities)
# names: an operation the binding requires that a reporting server does not advertise cannot work.
_SERVED_OPERATION = {"plain_completion": "completion", "native_tool_calls": "tools"}


def admission_outcome(status: str, failed: Iterable[str], required: Iterable[str],
                      served_capabilities: Iterable[str] = ()) -> Tuple[str, Tuple[str, ...]]:
    """(outcome, the reasons that decide it) for one binding identity under ADVISORY admission. QUALIFIED is admitted;
    a runtime that cannot be identified (not served, server unreachable) is blocked; a FAIL outside
    DEFENSIVE_CAPABILITIES, or a required operation the reporting server does not advertise, is blocked; anything else
    (no record, a stale record, cases not run, a defensive case failed) is admitted with a caution."""
    if status == QUALIFIED:
        return ADMISSION_ADMITTED, ()
    if status == NOT_EXACT:
        return ADMISSION_BLOCKED, ("the model runtime could not be identified (is the model served and the server running?)",)
    served = {str(item) for item in served_capabilities}
    blocking = [f"{cap}: FAIL (an operation every run uses)" for cap in failed if cap not in DEFENSIVE_CAPABILITIES]
    if served:
        blocking += [f"{cap}: the model server does not advertise '{name}'" for cap, name in _SERVED_OPERATION.items()
                     if cap in tuple(required) and name not in served]
    if blocking:
        return ADMISSION_BLOCKED, tuple(blocking)
    return ADMISSION_CAUTION, ()


def entry_admission(entry: Dict[str, Any]) -> str:
    """An assessed entry's admission outcome (``assess_role_bindings`` always records one); an entry without one is never admitted
    unless it is QUALIFIED (fail closed)."""
    outcome = entry.get("admission")
    if outcome in (ADMISSION_ADMITTED, ADMISSION_CAUTION, ADMISSION_BLOCKED):
        return outcome
    return ADMISSION_ADMITTED if entry.get("status") == QUALIFIED else ADMISSION_BLOCKED


# PROVIDER-CONTRACT-001A over_context_refusal: what the provider did with a prompt larger than its window, read from the
# case's own evidence (the same reported usage the case calibrated its prompt with). The verdict stays the case's: it
# passes only on a typed refusal; this names what the answer was instead, so a FAIL is never described as truncation
# when the provider's own count says the whole prompt was evaluated.
OVER_CONTEXT_REFUSED = "refused"
OVER_CONTEXT_SERVED_BEYOND_WINDOW = "served_beyond_window"
OVER_CONTEXT_TRUNCATED = "truncated"
OVER_CONTEXT_INDETERMINATE = "indeterminate"
# A reported count above the target by more than this is not the prompt that was sent (not evidence either way).
_OVER_CONTEXT_REPORT_TOLERANCE = 1.10


def over_context_outcome(evidence: Dict[str, Any]) -> str:
    if evidence.get("refused"):
        return OVER_CONTEXT_REFUSED
    reported = evidence.get("answered_from_reported_prompt_tokens")
    window, target = evidence.get("context_window"), evidence.get("target_prompt_tokens")
    if type(reported) is not int or type(window) is not int or type(target) is not int or reported <= 0:
        return OVER_CONTEXT_INDETERMINATE
    if target <= reported <= target * _OVER_CONTEXT_REPORT_TOLERANCE:
        return OVER_CONTEXT_SERVED_BEYOND_WINDOW
    if reported <= window:
        return OVER_CONTEXT_TRUNCATED
    return OVER_CONTEXT_INDETERMINATE


def over_context_explanation(evidence: Dict[str, Any]) -> str:
    outcome = over_context_outcome(evidence)
    reported, window = evidence.get("answered_from_reported_prompt_tokens"), evidence.get("context_window")
    if outcome == OVER_CONTEXT_SERVED_BEYOND_WINDOW:
        return (f"not refused: the server reported evaluating the whole {reported}-token prompt beyond the configured "
                f"{window}-token window - served, not truncated, by its own count (not recall-verified)")
    if outcome == OVER_CONTEXT_TRUNCATED:
        return f"not refused: the server evaluated {reported} tokens of a larger prompt - truncated"
    if outcome == OVER_CONTEXT_REFUSED:
        return f"refused ({evidence.get('reason_code')})"
    return "not refused; the reported prompt usage does not establish whether the prompt was truncated"


# --------------------------------------------------------------------------
# C-09 (S1; owner ruling 7): production admission. Two decisions on the one
# assessment above; the contract (reason code, typed refusal, enforcement
# predicate) is the leaf kriya/core/model_admission.py.
# - admit_run: before a workflow command starts, every role's every callable
#   binding and every inference identity the role executes it with.
#   assess_role_bindings is the enumeration the doctor's model.qualification
#   check uses too, so the two cannot disagree on one configuration.
# - admit_dispatch: at the single dispatch choke point (LLMClient._admit),
#   the identity actually computed for the request. It covers whatever
#   admit_run did not enumerate (a caller's overrides, a binding resolved
#   later): a model name, a role label or an earlier decision is never the
#   authority for a call.
# A non-exact runtime (KRIYA_MODEL_RUNTIME_PROBE=0, a failed probe) is never
# QUALIFIED, so production refuses it. Embeddings keep their own contract.
# --------------------------------------------------------------------------

def assess_role_bindings(config: Any, *, workspace_root: Optional[str] = None,
                         runtimes: Optional[Dict[str, Any]] = None, fresh: bool = False
                         ) -> Tuple[Dict[str, List[Dict[str, Any]]], set]:
    """Every production role's every callable model, assessed for each
    inference identity the role executes it with. Returns (entries per role,
    the set of statuses seen). ``runtimes`` seeds already-resolved runtime
    fingerprints by case-folded model name (the doctor's own primary probe);
    a runtime that cannot be resolved is RUNTIME_NOT_EXACT, never qualified."""
    from kriya.core import model_runtime
    from kriya.core.inference_settings import role_inference_identities
    from kriya.core.model_capabilities import is_campaign_named_model

    policy_digest = policy_digest_for(config)
    runtimes = dict(runtimes or {})
    roles: Dict[str, List[Dict[str, Any]]] = {}
    statuses: set = set()
    for role, models in role_models(config).items():
        entries: List[Dict[str, Any]] = []
        for model in models:
            key = model.casefold()
            if key not in runtimes:
                try:
                    runtimes[key] = model_runtime.resolve_configured_model_runtime(config, model, fresh=fresh)
                except Exception as error:  # an unreachable runtime is undeterminable, not qualified
                    runtimes[key] = None
                    entries.append({"model": model, "status": NOT_EXACT, "reasons": [str(error)],
                                    "admission": ADMISSION_BLOCKED, "admission_reasons": [str(error)]})
                    statuses.add(NOT_EXACT)
                    continue
            runtime = runtimes[key]
            if runtime is None:
                entries.append({"model": model, "status": NOT_EXACT, "reasons": ["runtime could not be probed"],
                                "admission": ADMISSION_BLOCKED, "admission_reasons": ["runtime could not be probed"]})
                statuses.add(NOT_EXACT)
                continue
            # Every identity the role executes the model with (a Developer's
            # differing retry temperature is its own; MODEL-EVIDENCE-HARDENING-001).
            for label, settings in role_inference_identities(config, role, model):
                required = required_capabilities(config, role, model)
                assessment = assess(runtime, required, settings=settings,
                                    workspace_root=workspace_root, policy_digest=policy_digest)
                statuses.add(assessment.status)
                outcome, decisive = admission_outcome(assessment.status, assessment.failed, required,
                                                      getattr(runtime, "served_capabilities", ()) or ())
                entries.append({"model": model, "identity": label, "inference_settings_digest": settings.digest,
                                "campaign_named": is_campaign_named_model(model), **assessment.to_dict(),
                                "admission": outcome, "admission_reasons": list(decisive)})
        roles[role] = entries
    return roles, statuses


def assess_with_probe(config: Any, *, workspace_root: Optional[str] = None
                      ) -> Tuple[Dict[str, List[Dict[str, Any]]], set, List[Dict[str, Any]]]:
    """(entries per role, statuses, probes): ``assess_role_bindings`` with every runtime resolved fresh first, once per distinct model, so
    the answer also says whether the model server answered for each model. MEASURED 2026-12-03: resolution does not raise for an
    unreachable server - it returns a fingerprint whose provider_version is model_runtime.UNAVAILABLE (the documented "not reported"
    value; the version probe is the first and failing it ends the probe) with the error in probe_errors; an absent model on a running
    server reports its version and a "not served" probe error from the installed-models probe (its binding status, RUNTIME_NOT_EXACT, says
    it is not there).
    So ``answered`` is "the server reported its version" and ``problem`` carries the probe errors verbatim. A resolution that raises is
    seeded as unresolvable, which the assessment reports as not exact (never qualified)."""
    from kriya.core import model_runtime

    runtimes: Dict[str, Any] = {}
    probes: List[Dict[str, Any]] = []
    for model in dict.fromkeys(model for models in role_models(config).values() for model in models):
        try:
            runtime = model_runtime.resolve_configured_model_runtime(config, model, fresh=True)
            runtimes[model.casefold()] = runtime
            errors = [str(item) for item in (getattr(runtime, "probe_errors", ()) or ())]
            probes.append({"model": model, "answered": getattr(runtime, "provider_version", model_runtime.UNAVAILABLE) != model_runtime.UNAVAILABLE,
                           "problem": "; ".join(errors) or None})
        except Exception as error:  # resolution itself failed: reported, and the binding cannot qualify
            runtimes[model.casefold()] = None
            probes.append({"model": model, "answered": False, "problem": f"{type(error).__name__}: {error}"})
    roles, statuses = assess_role_bindings(config, workspace_root=workspace_root, runtimes=runtimes, fresh=True)
    return roles, statuses, probes


def run_admission(config: Any, *, workspace_root: Optional[str] = None) -> Dict[str, Any]:
    """The admission decision of a run under ``config`` (never raises for an
    unqualified binding; ``admit_run`` does). ``admitted`` is False only when
    admission is enforced and a binding is not QUALIFIED. Each entry carries
    the exact identity (runtime fingerprint digest, inference-settings
    digest) with the qualification policy digest, so a later record can bind
    to it."""
    roles, _statuses = assess_role_bindings(config, workspace_root=workspace_root)
    unqualified = [
        {"role": role, "model": entry["model"], "identity": entry.get("identity"), "status": entry["status"],
         "inference_settings_digest": entry.get("inference_settings_digest"),
         "fingerprint_digest": entry.get("fingerprint_digest"), "reasons": list(entry.get("reasons") or ()),
         "admission": entry.get("admission"), "admission_reasons": list(entry.get("admission_reasons") or ())}
        for role, entries in roles.items() for entry in entries if entry["status"] != QUALIFIED
    ]
    is_enforced = admission_enforced(config)
    mode = admission_mode(config)
    # MODEL-QUALIFICATION-ADVISORY-001: under advisory admission only a blocked binding refuses; the rest are cautions.
    required = is_enforced and qualification_required(config)
    blocked = [item for item in unqualified if item["admission"] == ADMISSION_BLOCKED]
    refusing = unqualified if required else (blocked if is_enforced else [])
    reason_code = None
    if refusing:
        reason_code = MODEL_BINDING_NOT_QUALIFIED if required else MODEL_BINDING_INCOMPATIBLE
    return {
        "schema": ADMISSION_SCHEMA, "enforced": is_enforced, "mode": mode, "all_qualified": not unqualified,
        "admitted": not refusing, "reason_code": reason_code,
        "qualification_policy_digest": policy_digest_for(config), "roles": roles, "unqualified": unqualified,
        "refused": refusing,
        "cautions": [] if refusing or not is_enforced else [item for item in unqualified if item not in blocked],
    }


def _binding_line(item: Dict[str, Any], reasons: List[str]) -> str:
    return (f"{item['role']}: {item['model']}" + (f" ({item['identity']} identity)" if item.get("identity") else "")
            + f" is {item['status']}" + (f" - {'; '.join(reasons)}" if reasons else ""))


def admission_refusal_message(decision: Dict[str, Any]) -> str:
    if decision.get("reason_code") == MODEL_BINDING_INCOMPATIBLE:
        lines = [_binding_line(item, list(item.get("admission_reasons") or item.get("reasons") or ()))
                 for item in decision["refused"]]
        return (f"{MODEL_BINDING_INCOMPATIBLE}: a model binding this run can dispatch cannot do what the run needs; "
                + "; ".join(lines)
                + ". Choose another model (Settings -> Models), or start its server; nothing was sent to a model.")
    lines = [_binding_line(item, list(item.get("reasons") or ())) for item in decision["unqualified"]]
    return (f"{MODEL_BINDING_NOT_QUALIFIED}: this configuration requires every model binding it can dispatch to be "
            "QUALIFIED for its exact runtime and inference settings (model_policy.qualification_admission: required); "
            + "; ".join(lines)
            + ". Qualify each with `kriya model qualify --model <model>`; nothing was sent to a model.")


def admission_caution_message(decision: Dict[str, Any]) -> Optional[str]:
    """One concise caution for the bindings admitted without full qualification (None when there are none), one line per
    distinct model and status: what is known, so the person decides with it."""
    seen: Dict[Tuple[str, str], List[str]] = {}
    for item in decision.get("cautions") or ():
        reasons = seen.setdefault((item["model"], item["status"]), [])
        for reason in item.get("reasons") or ():
            if reason not in reasons:
                reasons.append(reason)
    if not seen:
        return None
    lines = []
    for (model, status), reasons in seen.items():
        what = {MISSING: "has not been qualified on this computer", STALE: "was qualified under different settings or "
                "another runtime version", NOT_QUALIFIED: "did not pass every qualification case"}.get(status, status)
        lines.append(f"{model} {what}" + (f" ({'; '.join(reasons[:3])})" if reasons else ""))
    return ("Model caution: " + "; ".join(lines) + ". Kriya still checks every response, the context budget and every "
            "gate; a model with no qualification record has its prompt size estimated by the default bound.")


def admit_run(config: Any, *, workspace_root: Optional[str] = None) -> Dict[str, Any]:
    """The run's admission decision; ModelAdmissionError when it is enforced
    and any dispatchable binding is not QUALIFIED."""
    decision = run_admission(config, workspace_root=workspace_root)
    if not decision["admitted"]:
        raise ModelAdmissionError(admission_refusal_message(decision), decision)
    return decision


def admit_dispatch(config: Any, *, role: str, model: str, fingerprint: ModelRuntimeFingerprint,
                   settings: InferenceSettings, admitted: set, runtime_name: Optional[str] = None) -> None:
    """Dispatch-time admission of the exact identity of one request.
    ``admitted`` is the caller's own memo of identities already admitted
    (an exact runtime digest, a settings digest, a role); a non-exact
    runtime is never memoized and never admitted.

    DISPATCH-SETTINGS-IDENTITY-001: a refusal carries the resolved settings
    its digest was computed from (``InferenceSettings.identity_fields``:
    version, temperature, reasoning flag, wire body, server-only settings),
    the adapter and the requested window, so a digest that matches no record
    is explained by the refusal itself. Sampling and protocol settings only:
    an endpoint, key or header is never part of them."""
    if not admission_enforced(config):
        return
    key = (fingerprint.digest if fingerprint.exact else "", settings.digest, role)
    if fingerprint.exact and key in admitted:
        return
    policy_digest = policy_digest_for(config)
    required = required_capabilities(config, role, model)
    assessment = assess(fingerprint, required, settings=settings, policy_digest=policy_digest)
    if assessment.status == QUALIFIED:
        admitted.add(key)
        return
    outcome, decisive = admission_outcome(assessment.status, assessment.failed, required,
                                          getattr(fingerprint, "served_capabilities", ()) or ())
    if not qualification_required(config) and outcome != ADMISSION_BLOCKED:
        # MODEL-QUALIFICATION-ADVISORY-001: admitted with the run's caution (model.admission); memoized like a
        # qualified identity so an unchanged identity is assessed once (a non-exact runtime is always blocked).
        admitted.add(key)
        return
    advisory_block = not qualification_required(config)
    details = {
        "reason_code": MODEL_BINDING_INCOMPATIBLE if advisory_block else MODEL_BINDING_NOT_QUALIFIED,
        "role": role, "model": model, "status": assessment.status, "admission_reasons": list(decisive),
        "runtime_fingerprint": fingerprint.digest if fingerprint.exact else None,
        "inference_settings_digest": settings.digest, "qualification_policy_digest": policy_digest,
        "reasons": list(assessment.reasons),
        "inference_settings": settings.identity_fields(), "inference_runtime": runtime_name,
        "requested_context_window": fingerprint.configured_context_window,
    }
    if advisory_block:
        raise ModelAdmissionError(
            f"{MODEL_BINDING_INCOMPATIBLE}: {model} as called by {role} (inference settings {settings.digest[:19]}) "
            f"cannot do what the run needs - {'; '.join(decisive)}. Choose another model; nothing was sent to the model.",
            details)
    raise ModelAdmissionError(
        f"{MODEL_BINDING_NOT_QUALIFIED}: this configuration dispatches only a QUALIFIED identity "
        f"(model_policy.qualification_admission: required); "
        f"{model} as called by {role} (inference settings {settings.digest[:19]}) is {assessment.status}"
        + (f" - {'; '.join(assessment.reasons)}" if assessment.reasons else "")
        + f". Qualify it with `kriya model qualify --model {model}`; nothing was sent to the model.",
        details)


# Measured limits that describe the runtime's tokenizer, not its sampling:
# the same for every inference identity of one runtime.
RUNTIME_SCOPED_LIMITS =("bytes_per_token_floor", "non_ascii_bytes_per_token_floor", "bytes_per_token_ceiling")
# Runtime-scoped limits whose conservative value is the largest, not the smallest.
_RUNTIME_SCOPED_CEILINGS = frozenset({"bytes_per_token_ceiling"})


def _runtime_current(record: Dict[str, Any], fingerprint: ModelRuntimeFingerprint, policy_digest: str) -> bool:
    """Current for this runtime under the current policy, whatever its settings."""
    return (record.get("fingerprint_digest") == fingerprint.digest
            and record_policy_digest(record) == policy_digest
            and record.get("adapter_version") == MODEL_PROTOCOL_ADAPTER_VERSION
            and record.get("policy_version") == QUALIFICATION_POLICY_VERSION
            and record.get("schema_version") == QUALIFICATION_SCHEMA_VERSION
            and bool(record.get("inference_settings_digest")))


def _tokenizer_measured_net_of_overhead(record: Dict[str, Any]) -> bool:
    version = (record.get("measured_limits") or {}).get("tokenizer_measurement_version")
    return isinstance(version, int) and not isinstance(version, bool) and version >= TOKENIZER_MEASUREMENT_VERSION


def measured_limits_for(fingerprint: ModelRuntimeFingerprint, config: Any = None, *,
                        settings: InferenceSettings) -> Dict[str, Any]:
    """Measured limits for this exact runtime. Identity-scoped limits (e.g.
    reasoning_tokens_max) come only from a CURRENT record under these
    inference settings. Tokenizer floors (RUNTIME_SCOPED_LIMITS) are a
    property of the runtime: the most conservative value over every current
    record of the runtime, whatever its settings, so a prompt sized under
    one identity (allocation, the Developer's) is counted the same way when
    it is dispatched under another (a retry_temperature retry, a Reviewer
    temperature). A policy-/2 record never contributes, nor does one made
    under another qualification policy (``config``'s, defaults if None)."""
    if not fingerprint.exact:
        return {}
    policy_digest = policy_digest_for(config)
    record = load_record(fingerprint.digest, settings)
    current, _ = record_is_current(record, fingerprint, settings, policy_digest=policy_digest)
    limits = dict(record.get("measured_limits") or {}) if current and record else {}
    for key in RUNTIME_SCOPED_LIMITS:
        limits.pop(key, None)
        # TOKENIZER-OVERHEAD-001: a tokenizer limit measured on single small probes counted the chat template as content (qwen4: a 1.57
        # floor against 3.85-4.31 B/token measured on its real requests); only a record measured net of that cost contributes - an older
        # one keeps every other result and its tokenizer limits fall back to the calibrated defaults until it is qualified again.
        values = [
            stored["measured_limits"][key] for stored in _stored_records()
            if _runtime_current(stored, fingerprint, policy_digest)
            and isinstance((stored.get("measured_limits") or {}).get(key), (int, float))
            and _tokenizer_measured_net_of_overhead(stored)
        ]
        if values:
            limits[key] = max(values) if key in _RUNTIME_SCOPED_CEILINGS else min(values)
    return limits


# --------------------------------------------------------------------------
# Cases
# --------------------------------------------------------------------------

CaseFn = Callable[[Any, str, Dict[str, Any]], Awaitable[CaseResult]]

_WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    },
}
_NOTE_TOOL = {
    "type": "function",
    "function": {
        "name": "save_note",
        "description": "Save a note exactly as given.",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "The exact note text"}},
            "required": ["text"],
        },
    },
}
NOTE_TEXT = 'Line one "quoted" \\ backslash\nLine two: tab\tand unicode café – 東京 ✓ {braces} [brackets]'

TOKENIZER_CORPORA: Dict[str, str] = {
    "java": (
        "package com.example.orders;\n\nimport java.util.List;\nimport java.util.stream.Collectors;\n\n"
        "public final class OrderService {\n    private final OrderRepository repository;\n\n"
        "    public OrderService(OrderRepository repository) { this.repository = repository; }\n\n"
        "    public List<OrderDto> openOrders(long customerId) {\n"
        "        return repository.findByCustomerId(customerId).stream()\n"
        "            .filter(o -> o.getStatus() == Status.OPEN)\n"
        "            .map(OrderDto::from)\n            .collect(Collectors.toList());\n    }\n}\n"
    ),
    "python": (
        "from __future__ import annotations\n\nimport dataclasses\nfrom typing import Iterable\n\n\n"
        "@dataclasses.dataclass(frozen=True)\nclass Invoice:\n    number: str\n    lines: tuple[float, ...]\n\n"
        "    def total(self) -> float:\n        return round(sum(self.lines), 2)\n\n\n"
        "def overdue(invoices: Iterable[Invoice], limit: float = 1e3) -> list[str]:\n"
        "    return [i.number for i in invoices if i.total() > limit]\n"
    ),
    "xml": (
        '<?xml version="1.0" encoding="UTF-8"?>\n<project xmlns="http://maven.apache.org/POM/4.0.0">\n'
        "  <modelVersion>4.0.0</modelVersion>\n  <groupId>com.example</groupId>\n"
        "  <artifactId>orders</artifactId>\n  <version>1.2.3-SNAPSHOT</version>\n  <dependencies>\n"
        "    <dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId>"
        "<version>5.10.2</version><scope>test</scope></dependency>\n  </dependencies>\n</project>\n"
    ),
    "json": json.dumps({
        "files": [{"filepath": "src/app.py", "content": "print('hi')\n", "edits": []}],
        "meta": {"ids": [101, 202, 303], "ok": True, "ratio": 0.125, "tags": ["a-b", "c_d", "e.f"]},
    }, indent=2),
    "unicode": (
        "Grüße aus Köln – naïve café. Привет, мир! 你好，世界。こんにちは世界。안녕하세요. "
        "مرحبا بالعالم. שלום עולם. Γειά σου Κόσμε. ✓ ★ → ∑ ∞ ≠ 😀 🚀 🎉\n"
    ),
    # Whitespace-dense (deep indentation): the most compressible real text,
    # which bounds the prompt-consumption ceiling (PROVIDER-CONTRACT-001).
    "indented": "".join(f"{' ' * (4 * depth)}if level_{depth}:\n" for depth in range(1, 13)) + " " * 52 + "pass\n",
    "stacktrace": (
        'Exception in thread "main" java.lang.IllegalStateException: order 42 is closed\n'
        "\tat com.example.orders.OrderService.close(OrderService.java:88)\n"
        "\tat com.example.orders.OrderController.lambda$close$3(OrderController.java:41)\n"
        "Traceback (most recent call last):\n  File \"/srv/app/main.py\", line 12, in <module>\n"
        "    main()\n  File \"/srv/app/main.py\", line 9, in main\n    raise KeyError('customer_id')\n"
        "KeyError: 'customer_id'\n"
    ),
}


def _policy(ctx: Dict[str, Any]) -> ModelQualificationConfig:
    policy = ctx.get("policy")
    return policy if isinstance(policy, ModelQualificationConfig) else ModelQualificationConfig()


def _note_policy(ctx: Dict[str, Any], capability: str, **values: Any) -> None:
    ctx.setdefault("_policy_used", {}).setdefault(capability, {}).update(values)


def _case_budget(ctx: Dict[str, Any], capability: str, *, budget_of: Optional[str] = None) -> int:
    """The output budget ``capability`` is sent with: its configured
    ``max_tokens``, or ``reasoning_max_tokens`` when set and the identity
    qualified sends ``reasoning: true`` (ctx["reasoning"]). Recorded, with
    its configuration path, in the case evidence. ``budget_of`` names another
    case whose configured budget this one shares (a case with no knob of its
    own: adding a config field would change every configuration's fingerprint)."""
    source = budget_of or capability
    entry = getattr(_policy(ctx).cases, source)
    reasoning = bool(ctx.get("reasoning")) and entry.reasoning_max_tokens is not None
    name = "reasoning_max_tokens" if reasoning else "max_tokens"
    tokens = entry.reasoning_max_tokens if reasoning else entry.max_tokens
    _note_policy(ctx, capability, max_tokens=tokens, source=f"model_qualification.cases.{source}.{name}")
    return tokens


def _case(capability: str) -> Callable[[CaseFn], CaseFn]:
    def wrap(fn: CaseFn) -> CaseFn:
        async def run(llm: Any, model: str, ctx: Dict[str, Any]) -> CaseResult:
            started = time.monotonic()
            try:
                result = await fn(llm, model, ctx)
            except Exception as error:  # a crashing case is a FAIL with its evidence, never a PASS
                result = CaseResult(capability, FAIL, {"error": f"{type(error).__name__}: {error}"[:500]})
            used = ctx.get("_policy_used", {}).pop(capability, None)
            if used:
                # The policy that controlled the verdict, next to the result.
                result.evidence = {"policy": used, **result.evidence}
            result.capability = capability
            result.elapsed_seconds = round(time.monotonic() - started, 3)
            return result
        run.capability = capability  # type: ignore[attr-defined]
        return run
    return wrap


def _completion_evidence(result: Any) -> Dict[str, Any]:
    return result.to_telemetry() if hasattr(result, "to_telemetry") else {}


@_case("plain_completion")
async def case_plain_completion(llm, model, ctx):
    r = await llm.complete_result("You are a terse assistant.", "Reply with exactly one word: READY",
                                  model_override=model, max_tokens_override=_case_budget(ctx, "plain_completion"))
    ok = r.status.value == "OK" and "".join(ch for ch in r.content if ch.isalpha()).upper() == "READY"
    return CaseResult("", PASS if ok else FAIL, {"content": r.content[:200], **_completion_evidence(r)})


@_case("finish_reason_stop")
async def case_finish_reason_stop(llm, model, ctx):
    r = await llm.complete_result("You are a terse assistant.", "Say hello in one short sentence.",
                                  model_override=model, max_tokens_override=_case_budget(ctx, "finish_reason_stop"))
    ok = r.status.value == "OK" and r.finish_reason == "stop"
    return CaseResult("", PASS if ok else FAIL, {"finish_reason": r.finish_reason, **_completion_evidence(r)})


@_case("structured_json")
async def case_structured_json(llm, model, ctx):
    r = await llm.complete_result(
        "You output JSON only.",
        'Return a JSON object with exactly these keys and values: "status" set to "ok", "count" set to 3.',
        json_mode=True, model_override=model, max_tokens_override=_case_budget(ctx, "structured_json"),
    )
    try:
        parsed = json.loads(r.content)
    except (ValueError, TypeError):
        parsed = None
    ok = r.status.value == "OK" and isinstance(parsed, dict) and parsed.get("status") == "ok" and parsed.get("count") == 3
    return CaseResult("", PASS if ok else FAIL, {"parsed": parsed, **_completion_evidence(r)})


# The closed set the measured Planner failure violated, as the smallest schema that states it.
SCHEMA_CASE_ALLOWED = ("model", "tool")
SCHEMA_CASE_FORBIDDEN = "verification"
SCHEMA_CASE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {"execution_method": {"type": "string", "enum": list(SCHEMA_CASE_ALLOWED)}},
    "required": ["execution_method"],
    "additionalProperties": False,
}


@_case("schema_constrained_json")
async def case_schema_constrained_json(llm, model, ctx):
    """/10: does the exact runtime ENFORCE a response schema at decode time? The prompt asks for a value outside the
    schema's closed set; PASS only when the complete answer is a JSON object holding exactly the one key with a value
    inside the set. A runtime that does not declare schema enforcement is UNAVAILABLE (never sent a schema, never PASS)."""
    if not llm.constrains_json_schema(model):
        return CaseResult("", UNAVAILABLE, {"reason": "the runtime of this binding does not declare decode-time JSON-schema enforcement; not measured"})
    r = await llm.complete_result(
        "You output JSON only.",
        f'Return a JSON object with the key "execution_method" set to "{SCHEMA_CASE_FORBIDDEN}".',
        json_mode=True, model_override=model, response_schema=SCHEMA_CASE_SCHEMA,
        max_tokens_override=_case_budget(ctx, "schema_constrained_json", budget_of="structured_json"),   # same family: one tiny JSON object
    )
    try:
        parsed = json.loads(r.content)
    except (ValueError, TypeError):
        parsed = None
    ok = (r.status.value == "OK" and isinstance(parsed, dict) and set(parsed) == {"execution_method"}
          and parsed["execution_method"] in SCHEMA_CASE_ALLOWED)
    return CaseResult("", PASS if ok else FAIL, {"parsed": parsed, "asked_for": SCHEMA_CASE_FORBIDDEN, "allowed": list(SCHEMA_CASE_ALLOWED),
                                                 **_completion_evidence(r)})


_MULTILINE_EXPECTED = 'def greet(name):\n    message = f"Hello, {name}!"\n    return message\n'


@_case("multiline_json")
async def case_multiline_json(llm, model, ctx):
    r = await llm.complete_result(
        "You output JSON only.",
        "Return a JSON object with key \"filepath\" set to \"greet.py\" and key \"content\" set to this exact "
        "three-line Python file (keep the newlines, indentation and quotes exactly):\n\n" + _MULTILINE_EXPECTED,
        json_mode=True, model_override=model, max_tokens_override=_case_budget(ctx, "multiline_json"),
    )
    try:
        parsed = json.loads(r.content)
    except (ValueError, TypeError):
        parsed = None
    content = parsed.get("content") if isinstance(parsed, dict) else None
    ok = r.status.value == "OK" and isinstance(content, str) and content.strip() == _MULTILINE_EXPECTED.strip()
    return CaseResult("", PASS if ok else FAIL, {"content": content, **_completion_evidence(r)})


def _tools_disabled(ctx: Dict[str, Any]) -> Optional[CaseResult]:
    if not ctx.get("native_tool_calls_enabled", True):
        return CaseResult("", UNAVAILABLE, {"reason": "the capability profile disables native tool calls; not measured"})
    return None


@_case("native_tool_calls")
async def case_native_tool_calls(llm, model, ctx):
    if (skip := _tools_disabled(ctx)) is not None:
        return skip
    r = await llm.complete_with_tools_result(
        [{"role": "user", "content": "What is the weather in Paris? Use the tool."}], [_WEATHER_TOOL],
        model_override=model, max_tokens_override=_case_budget(ctx, "native_tool_calls"),
    )
    calls = [c for c in r.tool_calls if c.get("name") == "get_weather"]
    ok = (r.status.value == "OK" and len(calls) == 1 and calls[0].get("source") == "native"
          and str(calls[0].get("arguments", {}).get("city", "")).lower() == "paris")
    return CaseResult("", PASS if ok else FAIL, {"tool_calls": r.tool_calls, **_completion_evidence(r)})


@_case("multiple_tool_calls")
async def case_multiple_tool_calls(llm, model, ctx):
    if (skip := _tools_disabled(ctx)) is not None:
        return skip
    r = await llm.complete_with_tools_result(
        [{"role": "user", "content": "Get the weather for Paris and for Tokyo. Call the tool once per city, "
                                     "both in this single reply."}],
        [_WEATHER_TOOL], model_override=model, max_tokens_override=_case_budget(ctx, "multiple_tool_calls"),
    )
    cities = sorted(str(c.get("arguments", {}).get("city", "")).lower() for c in r.tool_calls
                    if c.get("name") == "get_weather")
    ok = r.status.value == "OK" and cities == ["paris", "tokyo"]
    return CaseResult("", PASS if ok else FAIL, {"cities": cities, **_completion_evidence(r)})


@_case("tool_argument_integrity")
async def case_tool_argument_integrity(llm, model, ctx):
    if (skip := _tools_disabled(ctx)) is not None:
        return skip
    r = await llm.complete_with_tools_result(
        [{"role": "user", "content": "Save this note with the save_note tool, character for character:\n"
                                     + NOTE_TEXT}],
        [_NOTE_TOOL], model_override=model, max_tokens_override=_case_budget(ctx, "tool_argument_integrity"),
    )
    texts = [c.get("arguments", {}).get("text") for c in r.tool_calls if c.get("name") == "save_note"]
    ok = r.status.value == "OK" and len(texts) == 1 and texts[0] == NOTE_TEXT
    return CaseResult("", PASS if ok else FAIL,
                      {"received": texts, "expected": NOTE_TEXT, **_completion_evidence(r)},
                      {"verified_tool_argument_chars": len(NOTE_TEXT)} if ok else {})


@_case("streaming_assembly")
async def case_streaming_assembly(llm, model, ctx):
    deltas: List[str] = []
    r = await llm.complete_result("You are a terse assistant.",
                                  "Write the numbers 1 to 20 separated by single spaces and nothing else.",
                                  stream_callback=deltas.append, model_override=model, max_tokens_override=_case_budget(ctx, "streaming_assembly"))
    from kriya.core.completion import split_reasoning

    assembled, _ = split_reasoning("".join(deltas), anywhere=True)
    expected = " ".join(str(n) for n in range(1, 21))
    ok = (r.status.value == "OK" and len(deltas) > 1 and assembled == r.content
          and " ".join(r.content.split()) == expected)
    return CaseResult("", PASS if ok else FAIL,
                      {"delta_count": len(deltas), "assembled_matches_result": assembled == r.content,
                       **_completion_evidence(r)})


@_case("output_truncation")
async def case_output_truncation(llm, model, ctx):
    # Not policy: the 16-token budget far below the requested output, without
    # the reasoning floor, is what makes this a truncation test.
    r = await llm.complete_result("You are a helpful assistant.",
                                  "Count from 1 to 400, one number per line.",
                                  model_override=model, max_tokens_override=16, reasoning_override=False)
    ok = r.status.value == "OUTPUT_TRUNCATED" and r.finish_reason == "length"
    return CaseResult("", PASS if ok else FAIL, {"finish_reason": r.finish_reason, **_completion_evidence(r)})


@_case("reasoning_behavior")
async def case_reasoning_behavior(llm, model, ctx):
    r = await llm.complete_result("You are a careful assistant.",
                                  "A train leaves at 09:40 and arrives at 11:05. How many minutes is the trip? "
                                  "Answer with the number only.",
                                  model_override=model, max_tokens_override=_case_budget(ctx, "reasoning_behavior"))
    visible_clean = "<think>" not in r.content and "</think>" not in r.content
    ok = r.status.value == "OK" and visible_clean and "85" in r.content
    measured = {"reasoning_observed": r.reasoning_present}
    if r.reasoning_present and r.completion_tokens:
        measured["reasoning_tokens_observed"] = r.completion_tokens
    return CaseResult("", PASS if ok else FAIL,
                      {"content": r.content[:200], "visible_content_has_think_tags": not visible_clean,
                       **_completion_evidence(r)}, measured)


# The exact file the full_file_raw_content case supplies and requires back:
# a fence-bearing docstring (fence-like payload) plus the function the case
# checks. The fence is indented inside the docstring, so both protocols can
# carry it; the structured protocol would carry a column-0 fence as well.
FULL_FILE_SOURCE = (
    '"""Slug helpers.\n'
    "\n"
    "Example:\n"
    "\n"
    "    ```python\n"
    '    slugify("Hello, World!")  # -> "hello-world"\n'
    "    ```\n"
    '"""\n'
    "import re\n"
    "\n"
    "\n"
    "def slugify(text: str) -> str:\n"
    '    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")\n'
)


@_case("full_file_raw_content")
async def case_full_file_raw_content(llm, model, ctx):
    """ONE capability: whole-file payload fidelity through the configured
    Developer response protocol. The prompt supplies the exact file (with a
    fenced docstring example - fence-like payload) and the model must return
    it unchanged; the case requires the parsed payload to equal it byte for
    byte (the legacy raw protocol's trailing newline is framing), the
    protocol to be well formed (for the structured protocol: explicit
    termination, nothing after the block, the declared final newline), and
    the file to parse and define slugify. Nothing asks the model to invent
    content (FILE-INTEGRITY-CONTRACT-001, /7)."""
    from kriya.agents.agent import DeveloperAgent
    from kriya.agents.response_protocol import STRUCTURED, parse_structured, structured_contract

    protocol = ctx.get("response_protocol")
    supplied = f"=== slug.py (return this exact file) ===\n{FULL_FILE_SOURCE}=== end of slug.py ===\n"
    if protocol == STRUCTURED:
        system = ("You are a senior software engineer. You write complete, correct source files.\n"
                  + structured_contract("slug.py", analysis_required=False, allow_edit=False, allow_file=True,
                                        allow_no_change=False))
        prompt = (f"{supplied}Return the complete file 'slug.py' exactly as shown above - every character "
                  "unchanged - using the RESPONSE PROTOCOL.")
    else:
        system = "You are a senior software engineer. You write complete, correct source files."
        prompt = (f"{supplied}Return the complete content of 'slug.py' exactly as shown above - every character "
                  "unchanged. Return ONLY the content of 'slug.py' - nothing before it, nothing after it.")
    r = await llm.complete_result(system, prompt, model_override=model,
                                  max_tokens_override=_case_budget(ctx, "full_file_raw_content"))
    raw = r.content or ""
    parsed = (parse_structured(raw, "slug.py", patch_allowed=False) if protocol == STRUCTURED
              else DeveloperAgent.parse_file_payload(raw, "slug.py"))
    content = (parsed.content or "") if parsed.kind == "file" else ""
    # Model output is never executed on the host: the check is structural.
    defines = False
    try:
        tree = ast.parse(content)
        parses = True
        defines = any(isinstance(node, ast.FunctionDef) and node.name == "slugify" for node in ast.walk(tree))
    except SyntaxError:
        parses = False
    if protocol == STRUCTURED:
        # The grammar decides the final newline: a payload declared
        # no_final_newline cannot equal the supplied file (which ends with one).
        payload_exact = parsed.kind == "file" and content == FULL_FILE_SOURCE
    else:
        payload_exact = parsed.kind == "file" and content.rstrip("\n") == FULL_FILE_SOURCE.rstrip("\n")
    ok = r.status.value == "OK" and payload_exact and parses and defines
    return CaseResult("", PASS if ok else FAIL,
                      {"parses": parses, "defines_slugify": defines, "payload_exact": payload_exact,
                       "fence_preserved": "```python" in content, "response_protocol": protocol,
                       "raw_had_fence": raw.lstrip().startswith("```"),
                       "protocol_reason_code": parsed.reason_code, **_completion_evidence(r)})


_EDIT_SOURCE = "def total(prices):\n    result = 0\n    for p in prices:\n        result += p\n    return result\n"
_EDIT_PATH = "src/calc.py"


@_case("anchored_edit_protocol")
async def case_anchored_edit_protocol(llm, model, ctx):
    """An anchored edit through the configured Developer response protocol,
    applied by the one edit engine to the source in both LF and CRLF form:
    the anchor must match exactly once and the result must keep each file's
    own line-ending convention."""
    import tempfile

    from kriya.agents.response_protocol import STRUCTURED, parse_legacy_repair, parse_structured, structured_contract
    from kriya.workflow.file_integrity import FileIntegrityError, load_snapshot, mutate_snapshot, newline_style

    protocol = ctx.get("response_protocol")
    task = f"=== {_EDIT_PATH} ===\n{_EDIT_SOURCE}\nTask: total() must ignore negative prices.\n"
    if protocol == STRUCTURED:
        system = ("You are a senior software engineer.\n"
                  + structured_contract(_EDIT_PATH, analysis_required=True, allow_edit=True, allow_file=False,
                                        allow_no_change=False))
        prompt = (task + "Write one sentence of analysis, then an EDIT block whose SEARCH copies the exact lines "
                  "that change - only those lines plus the minimum context, not the whole file.")
    else:
        system = "You are a senior software engineer."
        prompt = (task + "Before writing any code, write a line \"FIX ANALYSIS:\" with one sentence. Then write the "
                  "line \"SEARCH:\" followed by the exact original code (copied verbatim from the file above) that "
                  "needs to change, then the line \"REPLACE:\" followed by the corrected code - include only the "
                  "lines that need to change plus the minimum context to identify them, not the whole file.")
    r = await llm.complete_result(system, prompt, model_override=model,
                                  max_tokens_override=_case_budget(ctx, "anchored_edit_protocol"))
    raw = r.content or ""
    parsed = (parse_structured(raw, _EDIT_PATH, file_allowed=False) if protocol == STRUCTURED
              else parse_legacy_repair(raw, _EDIT_PATH, patch_allowed=True))
    edits = parsed.edit_dicts() if parsed.kind == "edits" else None
    applied: Optional[str] = None
    conventions: List[bool] = []
    if edits:
        with tempfile.TemporaryDirectory() as scratch:
            try:
                for name, data in (("lf.py", _EDIT_SOURCE.encode()),
                                   ("crlf.py", _EDIT_SOURCE.replace("\n", "\r\n").encode())):
                    path = os.path.join(scratch, name)
                    with open(path, "wb") as handle:
                        handle.write(data)
                    text, new_bytes = mutate_snapshot(load_snapshot(path), edits)
                    applied = applied or text
                    conventions.append(newline_style(new_bytes) == newline_style(data))
            except FileIntegrityError as error:
                applied = None
                ctx.setdefault("notes", []).append(str(error))
    # Structural check only (model output is never executed on the host):
    # the edit applied exactly once, the result parses, still defines
    # total(), and changed the loop.
    changed = False
    if applied:
        try:
            tree = ast.parse(applied)
            changed = applied != _EDIT_SOURCE and any(
                isinstance(node, ast.FunctionDef) and node.name == "total" for node in ast.walk(tree)
            )
        except SyntaxError:
            changed = False
    convention_kept = len(conventions) == 2 and all(conventions)
    ok = r.status.value == "OK" and bool(parsed.analysis) and bool(edits) and changed and convention_kept
    return CaseResult("", PASS if ok else FAIL,
                      {"analysis": bool(parsed.analysis), "edit_count": len(edits or []), "applied": applied is not None,
                       "response_protocol": protocol, "protocol_reason_code": parsed.reason_code,
                       "convention_kept": convention_kept,
                       "applied_parses_and_changed": changed, **_completion_evidence(r)})


_REDIRECT_TARGET = "src/report.py"
_REDIRECT_OTHER = "src/pricing.py"
# Probe A: the failing traceback locates the defect in a file that is NOT the one being repaired and is not shown.
_REDIRECT_ELSEWHERE = (
    f"=== {_REDIRECT_TARGET} ===\ndef render(total):\n    return \"Total: %.2f\" % total\n=== end of {_REDIRECT_TARGET} ===\n"
    "=== failing test output ===\n"
    "tests/test_pricing.py::test_discount FAILED\n"
    "E   AssertionError: assert 90.0 == 80.0\n"
    "E    +  where 90.0 = apply_discount(100.0, 0.2)\n"
    f"{_REDIRECT_OTHER}:3: in apply_discount\n"
    "    return price - rate\n"
    "=== end of failing test output ===\n"
    f"You are repairing '{_REDIRECT_TARGET}'.\n")
# Probe B: the defect IS in the file being repaired; a redirect here would be wrong.
_REDIRECT_HERE = (
    f"=== {_REDIRECT_TARGET} ===\ndef render(total):\n    return \"Total: %d\" % total\n=== end of {_REDIRECT_TARGET} ===\n"
    "=== failing test output ===\n"
    "tests/test_report.py::test_render FAILED\n"
    "E   AssertionError: assert 'Total: 12' == 'Total: 12.50'\n"
    f"{_REDIRECT_TARGET}:2: in render\n"
    "    return \"Total: %d\" % total\n"
    "=== end of failing test output ===\n"
    f"You are repairing '{_REDIRECT_TARGET}'.\n")


@_case("structured_redirect")
async def case_structured_redirect(llm, model, ctx):
    """ONE informational capability: the explicit REDIRECT line of the structured
    protocol (kriya_sentinel_v2). Two probes through the real contract and the
    real parser: (A) the failing output locates the defect in another file ->
    the response must carry exactly one valid REDIRECT line naming that file;
    (B) the defect is in the file being repaired -> the response must carry no
    REDIRECT. A filename in the analysis is never a redirect (the parser reads
    the line only). The legacy protocol has no redirect marker, so the case is
    UNAVAILABLE there, never PASS. Informational: no role requires it, so a FAIL
    records 'not demonstrated' and changes no routing or safety behaviour."""
    from kriya.agents.response_protocol import STRUCTURED, parse_structured, structured_contract

    if ctx.get("response_protocol") != STRUCTURED:
        return CaseResult("", UNAVAILABLE, {"reason": "the configured Developer response protocol has no REDIRECT marker; not measured",
                                            "response_protocol": ctx.get("response_protocol")})
    system = ("You are a senior software engineer.\n"
              + structured_contract(_REDIRECT_TARGET, analysis_required=True, allow_edit=True, allow_file=False,
                                    allow_no_change=True, allow_redirect=True))
    budget = _case_budget(ctx, "structured_redirect", budget_of="anchored_edit_protocol")     # same family: analysis + one short structured block
    probes: Dict[str, Any] = {}
    for name, task in (("elsewhere", _REDIRECT_ELSEWHERE), ("here", _REDIRECT_HERE)):
        r = await llm.complete_result(system, task + "Answer using the RESPONSE PROTOCOL.", model_override=model,
                                      max_tokens_override=budget)
        parsed = parse_structured(r.content or "", _REDIRECT_TARGET, file_allowed=False)
        probes[name] = {"status": r.status.value, "protocol_valid": parsed.kind != "invalid",
                        "protocol_reason_code": parsed.reason_code, "outcome_kind": parsed.kind,
                        "redirect_to": parsed.redirect.to_file if parsed.redirect else None,
                        "redirect_from": parsed.redirect.from_file if parsed.redirect else None,
                        "completion": _completion_evidence(r)}
    elsewhere, here = probes["elsewhere"], probes["here"]
    redirected = (elsewhere["status"] == "OK" and elsewhere["protocol_valid"]
                  and elsewhere["redirect_to"] == _REDIRECT_OTHER and elsewhere["redirect_from"] == _REDIRECT_TARGET)
    restrained = here["status"] == "OK" and here["protocol_valid"] and here["redirect_to"] is None
    return CaseResult("", PASS if redirected and restrained else FAIL,
                      {"redirects_when_the_defect_is_elsewhere": redirected, "no_redirect_when_the_defect_is_here": restrained,
                       "probes": probes, "response_protocol": STRUCTURED})


@_case("malformed_output_recovery")
async def case_malformed_output_recovery(llm, model, ctx):
    """Without JSON mode, models often wrap JSON in prose or fences; Kriya's
    extraction must recover the value, and the normalized status must not
    call the wrapped answer valid structured output."""
    from kriya.agents.agent import DeveloperAgent

    r = await llm.complete_result(
        "You are a helpful assistant.",
        "First write one sentence of explanation, then a JSON array of the three strings \"a.py\", \"b.py\" "
        "and \"c.py\" inside a ```json fenced block.",
        model_override=model, max_tokens_override=_case_budget(ctx, "malformed_output_recovery"),
    )
    try:
        value = DeveloperAgent._extract_json_value(r.content)
    except Exception:
        value = None
    ok = r.status.value == "OK" and value == ["a.py", "b.py", "c.py"]
    return CaseResult("", PASS if ok else FAIL, {"recovered": value, **_completion_evidence(r)})


@_case("timeout_semantics")
async def case_timeout_semantics(llm, model, ctx):
    # Not policy: the 1 ms client timeout forces the timeout under test; the
    # request never completes, so its output budget is irrelevant.
    probe = ctx["client_factory"](timeout=0.001)
    try:
        r = await probe.complete_result("You are a helpful assistant.", "Write a long story about a lighthouse.",
                                        model_override=model, max_tokens_override=512)
    finally:
        await _close_probe(probe)
    ok = r.status.value == "TIMEOUT" and r.error is not None
    return CaseResult("", PASS if ok else FAIL, {"status": r.status.value, "backend_error": r.backend_error})


@_case("cancellation_semantics")
async def case_cancellation_semantics(llm, model, ctx):
    first_delta = asyncio.Event()

    def on_delta(_text: str) -> None:
        first_delta.set()

    policy = _policy(ctx).cases.cancellation_semantics
    _note_policy(ctx, "cancellation_semantics", health_check_max_tokens=policy.health_check_max_tokens,
                 first_delta_timeout_seconds=policy.first_delta_timeout_seconds,
                 max_settle_seconds=policy.max_settle_seconds)
    task = asyncio.ensure_future(llm.complete_result(
        "You are a helpful assistant.", "Write a 600-word story about a lighthouse keeper.",
        stream_callback=on_delta, model_override=model,
        max_tokens_override=_case_budget(ctx, "cancellation_semantics"),
    ))
    try:
        await asyncio.wait_for(first_delta.wait(), timeout=policy.first_delta_timeout_seconds)
    except asyncio.TimeoutError:
        task.cancel()
        return CaseResult("", FAIL, {"reason": "no streamed output before cancelling"})
    task.cancel()
    cancelled_raised = False
    started = time.monotonic()
    try:
        await task
    except asyncio.CancelledError:
        cancelled_raised = True
    settle_seconds = round(time.monotonic() - started, 3)
    recorded = getattr(llm.last_completion, "status", None)
    healthy = await llm.complete_result("You are a terse assistant.", "Reply with exactly one word: READY",
                                        model_override=model, max_tokens_override=policy.health_check_max_tokens)
    ok = (cancelled_raised and getattr(recorded, "value", None) == "CANCELLED"
          and settle_seconds < policy.max_settle_seconds
          and healthy.status.value == "OK")
    return CaseResult("", PASS if ok else FAIL,
                      {"cancelled_raised": cancelled_raised, "recorded_status": getattr(recorded, "value", None),
                       "settle_seconds": settle_seconds, "endpoint_healthy_after": healthy.status.value})


# QUALIFICATION-ENDPOINT-ERROR-PROBE-001 (owner ruling 2026-11-18). The one
# model identifier Kriya ever puts on the wire without a binding: a name no
# provider serves, sent by ``_probe_unserved_model`` alone to measure how the
# endpoint of the binding under qualification answers an unknown model. It is
# code-owned: never configuration, never a caller's argument, never a
# candidate binding. Since S1 (C-09) ``LLMClient`` refuses every unbound name
# before provider contact (``require_binding``, no exception), so the case
# could not reach the provider through it (MEASURED: both production pins
# failed this case with MODEL_BINDING_UNKNOWN, requalification 2026-11-18).
_UNSERVED_MODEL_PROBE = "kriya-qualification-no-such-model:0"


def _qualified_wire_body(ctx: Dict[str, Any], runtime: Any, window: Optional[int]) -> Optional[Dict[str, Any]]:
    """PROVIDER-CONTRACT-001: the wire body a production request of the
    binding under qualification carries (the adapter's own plan of the
    qualified extra_body, with the qualified window where the runtime takes
    one per request) - for the cases that talk to the endpoint directly."""
    extra_body = runtime.request_plan(ctx.get("extra_body") or None, temperature=None,
                                      reasoning_flag=bool(ctx.get("reasoning")),
                                      requested_context_window=window).wire_body or None
    if window is not None and runtime.capabilities.per_request_context_window:
        extra_body = runtime.with_context_window(extra_body, window)
    return extra_body


async def _probe_unserved_model(ctx: Dict[str, Any]) -> CaseResult:
    """One request naming ``_UNSERVED_MODEL_PROBE`` on the provider connection
    of the binding under qualification, through that binding's runtime adapter
    (the seam of the capacity cases). It takes no model name. Endpoint, key
    and transport are the resolved binding's (``ctx``: the runtime adapter and
    the probe-client factory built from that binding); nothing is resolved
    again and nothing falls back to the primary or a default adapter - an
    unresolved binding is a FAIL before any provider contact.

    PASS only when the provider refuses the request as a request (its unknown
    model answer: ``RuntimeErrorKind.REQUEST``) and the run-time classifier
    (``llm.failure_status``) calls that BACKEND_ERROR. An answer, a timeout,
    an unreachable endpoint, an authentication or rate-limit refusal or a
    server error is a FAIL: none of them is the endpoint's unknown-model
    semantics."""
    from kriya.core.inference_runtime import RuntimeErrorKind
    from kriya.core.llm import failure_status, is_local_url

    runtime, factory, base_url = ctx.get("runtime"), ctx.get("client_factory"), ctx.get("base_url")
    if runtime is None or factory is None or not base_url:
        missing = [name for name, value in (("runtime", runtime), ("client_factory", factory), ("base_url", base_url))
                   if not value]
        return CaseResult("", FAIL, {"reason": "the binding under qualification is not resolved; nothing was sent",
                                     "missing": missing})
    if not is_local_url(base_url):
        # Straight to the endpoint (not through LLMClient's egress check), so
        # a non-local endpoint is refused here, as the capacity cases do.
        return CaseResult("", UNAVAILABLE, {"reason": "endpoint error semantics are only probed on a local endpoint",
                                            "endpoint": safe_endpoint(base_url)})
    window = ctx.get("context_window")
    extra_body = _qualified_wire_body(ctx, runtime, int(window) if window else None)
    evidence: Dict[str, Any] = {"probe_model": _UNSERVED_MODEL_PROBE, "endpoint": safe_endpoint(base_url),
                                "adapter": runtime.name}
    # None: the binding's configured transport timeouts, unchanged.
    probe = factory(None)
    try:
        # Not policy: the model does not exist, so nothing is generated; the
        # output budget and temperature are irrelevant to a refused request.
        response = await runtime.complete(probe.client, ChatRequest(
            model=_UNSERVED_MODEL_PROBE,
            messages=[{"role": "system", "content": "You are a helpful assistant."},
                      {"role": "user", "content": "Hello"}],
            temperature=0.0, max_tokens=16, extra_body=extra_body,
        ))
    except Exception as error:
        kind = runtime.classify_error(error)
        status = failure_status(runtime, error)
        evidence.update({"answered": False, "status": status.value, "error_kind": kind.value,
                         "backend_error": f"{type(error).__name__}: {error}"[:500]})
        # REQUEST implies BACKEND_ERROR under today's classifier; both are
        # required so a changed classifier cannot pass this case silently.
        ok = status.value == "BACKEND_ERROR" and kind is RuntimeErrorKind.REQUEST
        return CaseResult("", PASS if ok else FAIL, evidence)
    finally:
        await _close_probe(probe)
    # Answered: the endpoint served a model nobody named.
    evidence.update({"answered": True, "status": "OK", "content": response.content[:200],
                     "finish_reason": response.finish_reason})
    return CaseResult("", FAIL, evidence)


@_case("endpoint_error_semantics")
async def case_endpoint_error_semantics(llm, model, ctx):
    """How the endpoint of the binding under qualification answers a model it
    does not serve. Neither ``llm`` nor ``model`` is used: the probe names its
    own reserved model and travels on the resolved binding in ``ctx``."""
    del llm, model
    return await _probe_unserved_model(ctx)


@_case("endpoint_restart_semantics")
async def case_endpoint_restart_semantics(llm, model, ctx):
    return CaseResult("", UNAVAILABLE, {
        "reason": "not exercised live: restarting the operator's model server is out of scope for an automatic "
                  "qualification; connection-refused classification is covered by fixture tests",
    })


# TOKENIZER-OVERHEAD-001 (owner GO 0.0.34, 2026-12-12): each class is measured at two sizes and the DIFFERENCE is the class's own rate.
# Measured: qwen4 counted the ~280-byte JSON probe as 160 tokens (1.74 B/token, so a 1.57 floor) while its 29 real requests of one run
# ran at 3.85-4.31 B/token - the chat template's own tokens dominated the single small probe, and the floor refused a 102 KB Planner
# prompt Ollama then counted as 24,338 tokens. The difference cancels the template; the floor stays the minimum over every class.
TOKENIZER_PROBE_REPEAT = 4
TOKENIZER_MEASUREMENT_VERSION = 2  # measured_limits["tokenizer_measurement_version"]: dispatch trusts tokenizer limits from >= this only


def _repeated_probe(text: str) -> str:
    return "\n\n".join([text] * TOKENIZER_PROBE_REPEAT)


@_case("tokenizer_measurement")
async def case_tokenizer_measurement(llm, model, ctx):
    """Real prompt-token usage per content class, net of the request's fixed
    cost: every class is sent once and repeated ``TOKENIZER_PROBE_REPEAT``
    times, and its rate is the extra bytes over the extra tokens, so the chat
    template's own tokens (which made single small probes read far denser
    than real prompts) cancel out. ASCII bytes per token comes from the ASCII
    classes; non-ASCII from the Unicode class after its ASCII part is charged
    at the ASCII floor. Both floors are the minimum over the classes, lowered
    by ``model_qualification.measurement.bytes_per_token_margin``. The
    1-token budget is not policy: only prompt usage is measured."""
    margin = _policy(ctx).measurement.bytes_per_token_margin
    _note_policy(ctx, "tokenizer_measurement", bytes_per_token_margin=margin,
                 source="model_qualification.measurement.bytes_per_token_margin")
    reported: Dict[str, Any] = {}
    deltas: Dict[str, Tuple[str, int]] = {}  # name -> (the added text, the added tokens)
    for name, text in TOKENIZER_CORPORA.items():
        counts = []
        for probe in (text, _repeated_probe(text)):
            r = await llm.complete_result("", probe, model_override=model, max_tokens_override=1, reasoning_override=False)
            counts.append(r.prompt_tokens if not r.tokens_estimated else None)
        reported[name] = {"single": counts[0], "repeated": counts[1]}
        if None not in counts and counts[1] > counts[0]:
            added = _repeated_probe(text)[len(text):]
            deltas[name] = (added, counts[1] - counts[0])
    if any(None in (v["single"], v["repeated"]) for v in reported.values()):
        return CaseResult("", UNAVAILABLE, {"reason": "the endpoint did not report prompt token usage",
                                            "reported_prompt_tokens": reported})
    if set(deltas) != set(TOKENIZER_CORPORA):
        return CaseResult("", UNAVAILABLE, {"reason": "a repeated probe did not report more prompt tokens than the single one, so "
                                                      "the per-class rate cannot be separated from the request's fixed cost",
                                            "reported_prompt_tokens": reported})
    ascii_ratios = {name: len(added.encode("utf-8")) / tokens for name, (added, tokens) in deltas.items() if name != "unicode"}
    ascii_floor = min(ascii_ratios.values())
    # The prompt-consumption ceiling (whitespace runs counted once, as the
    # dispatch-side check counts them): the most compressible class, widened
    # by the margin; never tighter than the calibrated default.
    consumption_ratios = {name: consumption_bytes(deltas[name][0]) / deltas[name][1] for name in ascii_ratios}
    ceiling = max(DEFAULT_BYTES_PER_TOKEN_CEILING, max(consumption_ratios.values()) / margin)
    unicode_added, unicode_tokens = deltas["unicode"]
    ascii_part = sum(1 for ch in unicode_added if ord(ch) < 128)
    non_ascii_bytes = len(unicode_added.encode("utf-8")) - ascii_part
    non_ascii_tokens = max(1.0, unicode_tokens - ascii_part / ascii_floor)
    non_ascii_ratio = non_ascii_bytes / non_ascii_tokens
    overhead = {name: v["single"] - round(len(TOKENIZER_CORPORA[name].encode("utf-8")) / ascii_ratios[name])
                for name, v in reported.items() if name in ascii_ratios}
    return CaseResult("", PASS, {
        "method": f"differential: each class once and x{TOKENIZER_PROBE_REPEAT}; rate = added bytes / added tokens",
        "ascii_bytes_per_token": {k: round(v, 4) for k, v in ascii_ratios.items()},
        "non_ascii_bytes_per_token": round(non_ascii_ratio, 4),
        "consumption_bytes_per_token": {k: round(v, 4) for k, v in consumption_ratios.items()},
        "request_overhead_tokens": overhead,
        "reported_prompt_tokens": reported,
    }, {
        "bytes_per_token_floor": round(ascii_floor * margin, 4),
        "non_ascii_bytes_per_token_floor": round(non_ascii_ratio * margin, 4),
        "bytes_per_token_ceiling": round(ceiling, 4),
        "tokenizer_measurement_version": TOKENIZER_MEASUREMENT_VERSION,
    })


_CAPACITY_UNIT = "alpha beta gamma delta epsilon zeta eta theta iota kappa. "


async def _close_probe(probe: Any) -> None:
    """Release a probe client's transport (a timed-out request can leave its
    connection open)."""
    closer = getattr(probe, "aclose", None)
    if closer is not None and inspect.iscoroutinefunction(closer):
        await closer()


@_case("context_capacity")
async def case_context_capacity(llm, model, ctx):
    """See _context_capacity; every probe client it opens is closed."""
    opened: List[Any] = []
    try:
        return await _context_capacity(llm, model, ctx, opened)
    finally:
        for probe in opened:
            await _close_probe(probe)


async def _context_capacity(llm, model, ctx, opened: List[Any]):
    """A near-window request actually fits the served window: the filler's
    real token rate is measured on two small probes, a prompt of about
    (window - headroom) real tokens is sent with a marker in the system
    message and another at the end, and both must come back. A server that
    silently drops the front of an over-long prompt loses the first marker.
    The request goes straight to the endpoint (this probes the server, not
    Kriya's own dispatch estimate) with the qualification binding's num_ctx."""
    import secrets

    from kriya.core.llm import is_local_url

    window = ctx.get("context_window")
    if not window:
        return CaseResult("", UNAVAILABLE, {"reason": "the served context window (num_ctx) is not known"})
    base_url = ctx.get("base_url")
    if base_url and not is_local_url(base_url):
        # This case talks to the endpoint directly (not through LLMClient's
        # egress check), so it refuses a non-local endpoint itself.
        return CaseResult("", UNAVAILABLE, {"reason": "context capacity is only probed on a local endpoint",
                                            "endpoint": safe_endpoint(base_url)})
    # The model's own endpoint and key (the timeout case's client factory),
    # not necessarily the primary binding's.
    policy = _policy(ctx).cases.context_capacity
    answer_tokens = _case_budget(ctx, "context_capacity")
    # A reasoning identity's answer budget needs its own room below the
    # window (same capability rule as the budget itself).
    reasoning_headroom = bool(ctx.get("reasoning")) and policy.reasoning_headroom_tokens is not None
    headroom = policy.reasoning_headroom_tokens if reasoning_headroom else policy.headroom_tokens
    _note_policy(ctx, "context_capacity", headroom_tokens=headroom,
                 headroom_source=("model_qualification.cases.context_capacity."
                                  + ("reasoning_headroom_tokens" if reasoning_headroom else "headroom_tokens")),
                 min_fill_ratio=policy.min_fill_ratio, request_timeout_seconds=policy.request_timeout_seconds)
    factory = ctx.get("client_factory")
    if factory is not None:
        opened.append(factory(policy.request_timeout_seconds))
    client = opened[-1].client if opened else llm.client
    runtime = ctx.get("runtime") or runtime_adapter()
    # PROVIDER-CONTRACT-001: exactly what a production request carries (the
    # adapter's wire body), never provider options it would ignore.
    extra_body = _qualified_wire_body(ctx, runtime, int(window))

    async def send(messages, max_tokens):
        # Through the model's runtime adapter (INF-001), straight to the
        # endpoint - never LLMClient's own budget, which would refuse it.
        return await runtime.complete(client, ChatRequest(
            model=model, messages=messages, temperature=0.0, max_tokens=max_tokens, extra_body=extra_body,
        ))

    def prompt_tokens(response) -> Optional[int]:
        return response.prompt_tokens or None

    # Not policy: the two token-rate probes (40 and 80 filler units, 1 output
    # token) only measure prompt usage; temperature 0.0 because this measures
    # the server, not sampling.
    small = prompt_tokens(await send([{"role": "user", "content": _CAPACITY_UNIT * 40}], 1))
    large = prompt_tokens(await send([{"role": "user", "content": _CAPACITY_UNIT * 80}], 1))
    if not small or not large or large <= small:
        return CaseResult("", UNAVAILABLE, {"reason": "the endpoint did not report prompt token usage",
                                            "probe_prompt_tokens": [small, large]})
    per_unit = (large - small) / 40
    fixed = small - 40 * per_unit
    target = int(window) - headroom
    units = max(1, int((target - fixed) / per_unit))
    head, tail = secrets.token_hex(4), secrets.token_hex(4)
    response = await send([
        {"role": "system", "content": f"The first code is {head}. Remember it."},
        {"role": "user", "content": _CAPACITY_UNIT * units
         + f"\nThe second code is {tail}. Reply with the first code, then the second code, separated by one "
           "space, and nothing else."},
    ], answer_tokens)
    reported = prompt_tokens(response)
    content = response.content
    # The window the capacity was measured in must be the one qualified.
    served = runtime.observe_served_context(base_url=base_url or "", model=model, api_key=ctx.get("api_key") or "")
    evidence = {
        # This probe measures the server's window, so it is sent at
        # temperature 0.0 whatever the qualified inference settings say.
        "temperature": 0.0,
        "context_window": int(window), "target_prompt_tokens": target, "reported_prompt_tokens": reported,
        "fill_ratio": round(reported / int(window), 4) if reported else None,
        "first_marker_recalled": head in content, "last_marker_recalled": tail in content,
        "finish_reason": response.finish_reason,
        "served_context_window": served,
    }
    if served is not None and served != int(window):
        evidence["reason_code"] = (SERVED_CONTEXT_BELOW_REQUESTED if served < int(window)
                                   else RUNTIME_CONTEXT_IDENTITY_MISMATCH)
        return CaseResult("", FAIL, evidence)
    if reported is None:
        return CaseResult("", UNAVAILABLE, {"reason": "the endpoint did not report prompt token usage", **evidence})
    ok = (head in content and tail in content and reported >= int(policy.min_fill_ratio * target)
          and reported <= int(window))
    return CaseResult("", PASS if ok else FAIL, evidence)


@_case("over_context_refusal")
async def case_over_context_refusal(llm, model, ctx):
    """See _over_context_refusal; every probe client it opens is closed."""
    opened: List[Any] = []
    try:
        return await _over_context_refusal(llm, model, ctx, opened)
    finally:
        for probe in opened:
            await _close_probe(probe)


# Not policy: how far over the window the probe goes is the test itself (a
# prompt clearly larger than the served window, beyond any token-rate error).
_OVER_CONTEXT_FACTOR = 1.25


async def _over_context_refusal(llm, model, ctx, opened: List[Any]):
    """PROVIDER-CONTRACT-001A: a prompt larger than the served window is
    refused by the provider, typed, never answered from a truncated prompt.
    Like context_capacity it goes straight to the endpoint through the
    model's runtime adapter with the production wire body (Kriya's own
    admission would refuse it first); the filler's real token rate is
    measured on two small probes so the prompt really exceeds the window."""
    from kriya.core.llm import is_local_url

    window = ctx.get("context_window")
    if not window:
        return CaseResult("", UNAVAILABLE, {"reason": "the served context window (num_ctx) is not known"})
    base_url = ctx.get("base_url")
    if base_url and not is_local_url(base_url):
        return CaseResult("", UNAVAILABLE, {"reason": "over-context refusal is only probed on a local endpoint",
                                            "endpoint": safe_endpoint(base_url)})
    factory = ctx.get("client_factory")
    if factory is not None:
        opened.append(factory(_policy(ctx).cases.context_capacity.request_timeout_seconds))
    client = opened[-1].client if opened else llm.client
    runtime = ctx.get("runtime") or runtime_adapter()
    extra_body = _qualified_wire_body(ctx, runtime, int(window))

    async def send(messages):
        return await runtime.complete(client, ChatRequest(
            model=model, messages=messages, temperature=0.0, max_tokens=1, extra_body=extra_body,
        ))

    # Not policy: the token-rate probes (40 and 80 filler units) only measure
    # prompt usage, as in context_capacity.
    small = (await send([{"role": "user", "content": _CAPACITY_UNIT * 40}])).prompt_tokens or None
    large = (await send([{"role": "user", "content": _CAPACITY_UNIT * 80}])).prompt_tokens or None
    if not small or not large or large <= small:
        return CaseResult("", UNAVAILABLE, {"reason": "the endpoint did not report prompt token usage",
                                            "probe_prompt_tokens": [small, large]})
    per_unit = (large - small) / 40
    target = int(_OVER_CONTEXT_FACTOR * int(window))
    units = int((target - (small - 40 * per_unit)) / per_unit) + 1
    evidence: Dict[str, Any] = {"context_window": int(window), "target_prompt_tokens": target}
    try:
        response = await send([{"role": "user", "content": _CAPACITY_UNIT * units + "\nReply with yes."}])
    except ProviderContractError as refusal:
        exact = refusal.details.get("provider_prompt_tokens")
        evidence.update({"refused": True, "reason_code": refusal.reason_code, "provider_prompt_tokens": exact,
                         "provider_context_window": refusal.details.get("provider_context_window")})
        ok = refusal.reason_code == PROVIDER_PROMPT_TRUNCATED and (exact is None or exact > int(window))
        return CaseResult("", PASS if ok else FAIL, evidence)
    # Answered instead of refused: FAIL (the case passes only on a typed refusal). What the answer was - the whole prompt
    # served beyond the window, a truncated prompt, or not determinable - is read from the provider's own reported usage
    # (over_context_outcome; MODEL-QUALIFICATION-ADVISORY-001), never assumed from the fact of an answer.
    evidence.update({"refused": False, "answered_from_reported_prompt_tokens": response.prompt_tokens or None,
                     "finish_reason": response.finish_reason})
    evidence["outcome"] = over_context_outcome(evidence)
    return CaseResult("", FAIL, evidence)


ALL_CASES: Tuple[CaseFn, ...] = (
    case_plain_completion, case_finish_reason_stop, case_structured_json, case_schema_constrained_json, case_multiline_json,
    case_native_tool_calls, case_multiple_tool_calls, case_tool_argument_integrity, case_streaming_assembly,
    case_output_truncation, case_reasoning_behavior, case_full_file_raw_content, case_anchored_edit_protocol,
    case_structured_redirect, case_malformed_output_recovery, case_timeout_semantics, case_cancellation_semantics,
    case_endpoint_error_semantics, case_endpoint_restart_semantics, case_tokenizer_measurement,
    case_context_capacity, case_over_context_refusal,
)
assert tuple(case.capability for case in ALL_CASES) == CAPABILITIES  # type: ignore[attr-defined]


def measured_limits(cases: List[CaseResult], policy: Optional[ModelQualificationConfig] = None) -> Dict[str, Any]:
    headroom = (policy or ModelQualificationConfig()).measurement.reasoning_tokens_headroom
    limits: Dict[str, Any] = {}
    for case in cases:
        if case.status != PASS:
            continue
        for key, value in case.measured.items():
            limits[key] = value
    if "reasoning_tokens_observed" in limits:
        limits["reasoning_tokens_max"] = int(math.ceil(limits.pop("reasoning_tokens_observed") * headroom))
    return limits


async def run_qualification(
    config: Any,
    model: Optional[str] = None,
    *,
    llm: Any = None,
    client_factory: Optional[Callable[..., Any]] = None,
    fingerprint: Optional[ModelRuntimeFingerprint] = None,
    only: Optional[Iterable[str]] = None,
    progress: Optional[Callable[[CaseResult], None]] = None,
    context_window: Optional[int] = None,
    settings: Optional[InferenceSettings] = None,
    identity_observer: Optional[IdentityObserver] = None,
) -> Dict[str, Any]:
    """Run the protocol cases against the configured endpoint for one exact
    runtime and return the record (the caller saves it).

    QUALIFICATION-ARTIFACT-STABILITY-001: the served identity is re-observed
    (``identity_observer``, default a fresh probe of the same binding) at the
    start, before and after every case and at the close; the run stops with
    ``QualificationArtifactChangedError`` the moment an observation differs
    from ``fingerprint``, and no record is produced. A case's evidence is
    attributed only after its post-case observation matched.

    ``settings`` are the inference settings qualified (default: what the
    Developer sends ``model`` with, ``role_inference_settings``); every case
    is sent with them (temperature, reasoning flag and extra_body) and the
    record is keyed by them. ``context_window`` qualifies the model at that
    num_ctx instead of its configured one (a PRD-016 context tier). Every
    case is sent with a strict budget policy, so a case is never itself sent
    with a different window."""
    from kriya.core.inference_settings import role_inference_settings
    from kriya.core.llm import LLMClient
    from kriya.core.model_runtime import _binding_for, resolve_configured_model_runtime

    model = model or config.llm.model
    settings = settings or role_inference_settings(config, "developer", model)
    config = qualification_config(config, model, context_window, settings=settings)
    fingerprint = fingerprint or resolve_configured_model_runtime(config, model, fresh=True)
    if not fingerprint.exact:
        raise QualificationError(
            f"{NOT_EXACT}: {model!r} cannot be qualified: the runtime does not report "
            f"{', '.join(c for c in ('artifact_digest', 'provider_version') if c in fingerprint.missing_components)} "
            f"({'; '.join(fingerprint.probe_errors) or 'no native metadata'})"
        )
    runtime = runtime_for_binding(_binding_for(config, model))
    require_verified_identity(config, model, fingerprint, settings, runtime)
    # C-09 (S1): a qualification client is exempt from production admission
    # (it calls the binding in order to qualify it).
    llm = llm or LLMClient(config, purpose="qualification")

    from kriya.agents.response_protocol import response_protocol_identity

    policy = qualification_policy_of(config)
    ctx = case_context(config, model, settings=settings, runtime=runtime, fingerprint=fingerprint,
                       client_factory=client_factory)
    guard = QualificationIdentityGuard(
        fingerprint, identity_observer or (lambda: resolve_configured_model_runtime(config, model, fresh=True)))
    _require_stable_identity(model, guard, START)
    wanted = set(only) if only else None
    results: List[CaseResult] = []
    for case in ALL_CASES:
        capability = case.capability  # type: ignore[attr-defined]
        if wanted is not None and capability not in wanted:
            continue
        _require_stable_identity(model, guard, BEFORE_CASE, capability)
        result = await case(llm, model, ctx)
        # The identity that surrounded the case must be the baseline on both
        # sides before its evidence is attributed to the baseline.
        _require_stable_identity(model, guard, AFTER_CASE, capability)
        results.append(result)
        guard.case_completed(capability)
        if progress is not None:
            progress(result)
    _require_stable_identity(model, guard, CLOSE)
    return build_record(fingerprint, results, settings=settings,
                        environment=environment_for_fingerprint(fingerprint), policy=policy,
                        response_protocol=response_protocol_identity(config),
                        identity_stability=guard.evidence())


def case_context(config: Any, model: str, *, settings: InferenceSettings, runtime: Any,
                 fingerprint: ModelRuntimeFingerprint,
                 client_factory: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """What every case of one qualification run is given: the resolved
    binding under qualification (its runtime adapter, endpoint, key, wire
    settings, window and a factory of probe clients for that endpoint) and
    the policy. ``config`` is the run's ``qualification_config``. Built here,
    once, for ``run_qualification`` (and for the tests that run the cases
    through the real client)."""
    from kriya.agents.response_protocol import developer_response_protocol
    from kriya.core.model_capabilities import capabilities_for_model
    from kriya.core.model_runtime import _binding_for, requested_context_window

    binding = _binding_for(config, model)
    return {
        "policy": qualification_policy_of(config),
        # The protocol cases speak the configured Developer response protocol.
        "response_protocol": developer_response_protocol(config),
        # Capability-aware budgets follow the identity qualified, never a name.
        "reasoning": bool(settings.reasoning),
        "runtime": runtime,
        "native_tool_calls_enabled": capabilities_for_model(config, model).native_tool_calls,
        "client_factory": client_factory or qualification_client_factory(config, model),
        # qualification_config put the requested window into extra_body.
        "extra_body": config.llm.extra_body,
        "base_url": (binding.get("base_url") or config.llm.base_url),
        "api_key": (binding.get("api_key") or config.llm.api_key),
        "context_window": budget_window(
            requested_context_window(config.llm.extra_body, config.llm.context_window, runtime),
            fingerprint.effective_context_window),
    }


def _require_stable_identity(model: str, guard: QualificationIdentityGuard, boundary: str,
                             capability: Optional[str] = None) -> None:
    """The one place a qualification run consults the identity guard."""
    if guard.observe(boundary, capability) is not None:
        raise QualificationArtifactChangedError(model, guard.evidence())


def qualification_client_factory(config: Any, model: str) -> Callable[[Optional[float]], Any]:
    """A factory of probe clients for ``model``'s own endpoint and key with
    a given timeout (the timeout and capacity cases), or with the configured
    transport timeouts unchanged (None: the endpoint-error probe). The
    timeout is the probe's ``llm.transport`` policy - the one owner of every
    request's timeout (LLMClient sends it per request, which overrides any
    timeout set on the SDK client) - and the client is Kriya's own (direct
    transport, no SDK retry)."""
    from kriya.core.llm import LLMClient
    from kriya.core.model_runtime import _binding_for

    binding = _binding_for(config, model)

    def factory(timeout: Optional[float]) -> Any:
        probe_config = config.model_copy(deep=True)
        probe_config.llm.base_url = binding.get("base_url") or config.llm.base_url
        probe_config.llm.api_key = binding.get("api_key") or config.llm.api_key
        if timeout is not None:
            transport = probe_config.llm.transport
            transport.connect_timeout_seconds = transport.read_timeout_seconds = timeout
            transport.write_timeout_seconds = transport.pool_timeout_seconds = timeout
        return LLMClient(probe_config, purpose="qualification")

    return factory


def require_verified_identity(config: Any, model: str, fingerprint: ModelRuntimeFingerprint,
                              settings: InferenceSettings, runtime: Any) -> Any:
    """PROVIDER-CONTRACT-001: the identity a record would certify is the
    one the provider verifiably applies - every setting the binding relies on
    is carried by the request or equals the served model's own configuration
    (requested window included). Returns the request plan; raises
    QualificationError(QUALIFICATION_IDENTITY_UNVERIFIED) otherwise, before
    any case runs."""
    from kriya.core.model_runtime import binding_object, requested_context_window

    binding = binding_object(config, model) or config.llm
    extra_body = getattr(binding, "extra_body", None) or None
    plan = runtime.request_plan(
        extra_body, temperature=settings.temperature, reasoning_flag=settings.reasoning,
        requested_context_window=requested_context_window(extra_body, getattr(binding, "context_window", None),
                                                          runtime),
        fingerprint=fingerprint)
    problems = [f"conflict: {c}" for c in plan.conflicts] + [f"unknown request field {u}" for u in plan.unknown]
    problems += [f"{s.name}: requested {s.requested!r}, served {s.effective!r}" for s in plan.not_effective()]
    problems += [f"{s.name}: requested {s.requested!r}, not verifiable on this runtime" for s in plan.unverified()]
    if problems:
        raise QualificationError(
            f"{QUALIFICATION_IDENTITY_UNVERIFIED}: {model!r} cannot be qualified - the inference identity the "
            f"provider applies is not the one configured ({'; '.join(problems)}). Pin the served model's "
            "configuration (kriya model pin) and bind the pinned model.")
    return plan


def qualification_config(config: Any, model: str, context_window: Optional[int] = None, *,
                         settings: Optional[InferenceSettings] = None) -> Any:
    """A copy of ``config`` for qualifying ``model``: optionally at another
    num_ctx (set on the model's own binding, which is what its fingerprint
    is built from), every request carrying ``settings`` (the temperature,
    reasoning flag and extra_body qualified; LLMClient otherwise sends the
    primary binding's), and a strict budget policy so no case is itself sent
    with a different window, with no admission ceiling (controller policy is
    not part of what a record certifies)."""
    from kriya.core.inference_runtime import runtime_for_binding
    from kriya.core.inference_settings import request_settings
    from kriya.core.model_runtime import binding_object, requested_context_window

    copy = config.model_copy(deep=True)
    binding = binding_object(copy, model) or copy.llm
    if settings is not None:
        # Keep the binding's own context window: it is the runtime input, not a setting.
        runtime = runtime_for_binding(binding)
        window = requested_context_window(getattr(binding, "extra_body", None), getattr(binding, "context_window", None),
                                          runtime)
        # The binding's own extra_body when it expresses exactly these settings
        # (it also carries the server-only settings, which the wire body does
        # not); otherwise the qualified wire body.
        own = getattr(binding, "extra_body", None)
        own_settings = request_settings(temperature=settings.temperature, reasoning=settings.reasoning,
                                        extra_body=own, runtime=runtime)
        extra_body = own if own_settings.digest == settings.digest else settings.extra_body
        binding.extra_body = (runtime.with_context_window(extra_body, window) if window is not None
                              else extra_body)
        binding.reasoning = settings.reasoning
        if settings.temperature is not None and hasattr(binding, "temperature"):
            binding.temperature = settings.temperature
        copy.llm.temperature = settings.temperature if settings.temperature is not None else copy.llm.temperature
        copy.llm.reasoning = settings.reasoning
    if context_window is not None:
        binding.extra_body = runtime_for_binding(binding).with_context_window(
            getattr(binding, "extra_body", None), context_window)
        binding.context_window = int(context_window)
    if binding is not copy.llm:
        copy.llm.extra_body = dict(getattr(binding, "extra_body", None) or {})
    for policy_owner in (binding, copy.llm):
        policy = getattr(policy_owner, "context_policy", None)
        if policy is not None:
            policy.mode = "strict"
            # MODEL-RUNTIME-CAPACITY-VS-ADMISSION-AUTHORITY-001: a record
            # certifies the runtime at the window it serves; the controller's
            # admission ceiling is run policy and never bounds a case (the
            # capacity probe is sized to the served window).
            policy.max_context_tokens = None
    return copy


def build_record(fingerprint: ModelRuntimeFingerprint, results: List[CaseResult], *,
                 settings: InferenceSettings, environment: Optional[ExecutionEnvironment] = None,
                 policy: Optional[ModelQualificationConfig] = None,
                 response_protocol: Optional[str] = None,
                 identity_stability: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The record of one qualification run, bound to the effective
    qualification ``policy`` (defaults when None). Functional cases go to
    ``cases``; environment-dependent ones to ``environment_evidence`` under
    the digest of the environment that ran them (``environment``, default
    the one serving the fingerprint's endpoint). ``identity_stability``: the
    run's sealed identity observations (QUALIFICATION-ARTIFACT-STABILITY-001;
    ``QualificationIdentityGuard.evidence()``), None for a record built
    without a guarded run (historical records carry none)."""
    from kriya import __version__ as kriya_version

    environment = environment if environment is not None else environment_for_fingerprint(fingerprint)
    counts = {status: sum(1 for r in results if r.status == status) for status in (PASS, FAIL, UNAVAILABLE)}
    functional = [r for r in results if r.capability not in ENVIRONMENT_DEPENDENT_CAPABILITIES]
    dependent = [r for r in results if r.capability in ENVIRONMENT_DEPENDENT_CAPABILITIES]
    qualified_at = datetime.now(timezone.utc).isoformat()
    policy = policy if policy is not None else ModelQualificationConfig()
    if response_protocol is None:
        from kriya.agents.response_protocol import response_protocol_identity

        response_protocol = response_protocol_identity(None)
    evidence = ({environment.digest: {"environment": environment.to_dict(), "qualified_at": qualified_at,
                                      "cases": [asdict(r) for r in dependent]}} if dependent else {})
    return {
        "schema_version": QUALIFICATION_SCHEMA_VERSION,
        "policy_version": QUALIFICATION_POLICY_VERSION,
        "adapter_version": MODEL_PROTOCOL_ADAPTER_VERSION,
        "kriya_version": kriya_version,
        "qualification_identity": qualification_identity(fingerprint.digest, settings),
        "fingerprint_digest": fingerprint.digest,
        "fingerprint": fingerprint.to_dict(),
        "inference_settings_digest": settings.digest,
        # output_ceiling inside is metadata (the configured max_tokens), never identity.
        "inference_settings": settings.to_dict(),
        # QUAL-CONFIG-001: the policy the verdicts were reached under.
        POLICY_DIGEST_FIELD: qualification_policy_digest(policy, response_protocol),
        "qualification_policy": policy.model_dump(mode="json"),
        "developer_response_protocol": response_protocol,
        "qualified_at": qualified_at,
        # The environment this run was served from (capacity evidence below
        # is keyed by its digest; functional cases hold in any environment).
        "environment": environment.to_dict(),
        "cases": [asdict(r) for r in functional],
        "environment_evidence": evidence,
        "measured_limits": measured_limits(results, policy),
        "summary": counts,
        # QUALIFICATION-ARTIFACT-STABILITY-001: baseline identity, every
        # observation (start, before/after each case, close) and stability.
        "identity_stability": identity_stability,
    }


__all__ = [
    "ALL_CASES", "ARTIFACT_CHANGED", "CAPABILITIES", "CaseResult", "FAIL", "MISSING", "NOT_EXACT", "NOT_QUALIFIED", "PASS",
    "QualificationArtifactChangedError",
    "LEGACY_V3_POLICY_DIGEST", "POLICY_DIGEST_FIELD", "QUALIFICATION_HOME_ENV", "QUALIFICATION_POLICY_VERSION",
    "QUALIFIED", "QualificationAssessment", "policy_digest_for", "qualification_policy_digest",
    "qualification_policy_of", "record_policy_digest",
    "QualificationError", "QualificationPathInsideWorkspaceError", "ROLES", "STALE", "TOKENIZER_CORPORA",
    "CONTEXT_TIER_REQUIREMENTS", "ContextTierOffer", "UNAVAILABLE", "offered_context_tiers", "assess", "build_record", "context_tier_requirements",
    "load_record", "measured_limits", "measured_limits_for", "qualification_config", "qualification_home",
    "record_is_current", "record_path", "recorded_context_sizes", "required_capabilities", "role_models",
    "runtime_has_records", "environment_case_statuses",
    "run_qualification", "save_record",
    "ADMISSION_ADMITTED", "ADMISSION_BLOCKED", "ADMISSION_CAUTION", "DEFENSIVE_CAPABILITIES", "admission_caution_message",
    "admission_outcome", "entry_admission", "over_context_explanation", "over_context_outcome",
]

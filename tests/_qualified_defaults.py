"""Test helper (DESKTOP-ONBOARDING-001, owner ruling 2026-12-03): make this host's DEFAULT model bindings qualified, for tests whose subject is
not model qualification but that run in a folder with no configuration file (where ``execution.preflight`` now admits a run only when the
default models are QUALIFIED). Only the two external facts are scripted - the model server's answer and the qualification records - so the
real ``assess_with_probe`` enumeration (``role_models``) and the real preflight blocker logic still run. conftest disables the runtime probe
(KRIYA_MODEL_RUNTIME_PROBE=0), so without this a folder with no configuration is always RUNTIME_NOT_EXACT, i.e. blocked."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any


def stub_qualified_defaults(monkeypatch: Any, *, status: str = "QUALIFIED", answered: bool = True, problem: str = "") -> None:
    """Every role binding assessed as ``status``; the server answers (reports a version) unless ``answered`` is False."""
    from kriya.core import model_qualification as mq
    from kriya.core import model_runtime

    runtime = SimpleNamespace(provider_version="0.40.19" if answered else model_runtime.UNAVAILABLE, probe_errors=(problem,) if problem else ())
    monkeypatch.setattr(model_runtime, "resolve_configured_model_runtime", lambda config, model, fresh=False: runtime)

    def assess(config, *, workspace_root=None, runtimes=None, fresh=False):
        roles = {role: [{"model": model, "identity": "normal", "status": status, "reasons": [] if status == "QUALIFIED" else [f"{model}: {status}"]}
                        for model in models] for role, models in mq.role_models(config).items()}
        return roles, {status}

    monkeypatch.setattr(mq, "assess_role_bindings", assess)

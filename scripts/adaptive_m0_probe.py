"""M0 adaptive Developer feasibility probe (owner-launched; uses the live local model).

Question it answers: can the CURRENT local model, through Kriya's EXISTING governed tool loop
(kriya/workflow/self_correction.py, unchanged), take a symptom-only task on a real project and drive
inspect -> edit -> contained build check -> observe failure -> correct -> passing build check by itself?

Authority (nothing new): configuration through load_config (SEC-009 authority + approvals, fail closed);
execution only through PolymorphicValidator.run_compile_check (a verification gate: fresh gate view,
ephemeral dependency scope, configured containment); writes only through the loop's AuthorizedFileWriter
with raw-revision checks. Same recipe as kriya/workflow/owner_recovery.py's self-correction call.
A model statement never decides the verdict: a SEPARATE, freshly built validator re-runs the build check
over every tracked file after the loop, and the written bytes must equal the loop's recorded revisions.

The prepared project is only cloned (read). Each trial works in its own fresh clone under --out.
"""

import argparse
import asyncio
import copy
import json
import os
import subprocess
import sys
import time

from kriya.build_info import version_line
from kriya.config import load_config
from kriya.core.llm import LLMClient
from kriya.policy.egress import dependency_lookup_decision
from kriya.repository.snapshot import file_raw_digest
from kriya.tools.validate import PolymorphicValidator, execution_evidence
from kriya.workflow.self_correction import run_self_correction_loop

TASK = ("The application fails at startup. Find the cause and fix it. "
        "Run recompile first to see what the project's build check reports, and run it again after each fix.")


def _git(cwd, *argv):
    # --no-optional-locks: a status check of the prepared project must not even create a transient index lock there
    return subprocess.run(["git", "--no-optional-locks", *argv], cwd=cwd, check=True, capture_output=True, text=True).stdout


class RecordingLLM:
    """Pass-through observer: forwards every call unchanged to the real LLMClient and keeps the exchange."""

    def __init__(self, llm):
        self.llm, self.exchanges = llm, []

    async def complete_with_tools(self, messages, tools, **kwargs):
        started = time.monotonic()
        result = await self.llm.complete_with_tools(messages, tools, **kwargs)
        self.exchanges.append({"seconds": round(time.monotonic() - started, 2), "messages_sent": copy.deepcopy(messages),
                               "content": result.get("content"), "tool_calls": result.get("tool_calls")})
        return result


class RecordingValidator:
    """Pass-through observer of the loop's validator: every build check still runs in PolymorphicValidator (its own gate, scope and
    containment); this only keeps each verdict's containment evidence (execution_evidence) for the trial record."""

    def __init__(self, validator):
        self.validator, self.checks = validator, []

    def __getattr__(self, name):
        return getattr(self.validator, name)

    def run_compile_check(self, files, **kwargs):
        result = self.validator.run_compile_check(files, **kwargs)
        self.checks.append({"success": bool(result.get("success")), "execution_evidence": execution_evidence(result)})
        return result


async def _trial(cfg, project, start, workdir, max_turns):
    clone = os.path.join(workdir, "workspace")
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", project, clone], check=True)
    _git(clone, "checkout", "-q", "--detach", start)
    if _git(clone, "status", "--porcelain").strip():
        raise SystemExit(f"clone of {start} is not clean")
    tracked = [p for p in _git(clone, "ls-files").splitlines() if p != ".gitignore"]

    llm = RecordingLLM(LLMClient(cfg))
    validator = RecordingValidator(PolymorphicValidator(clone, original_workspace_path=clone, autonomy_cfg=cfg.autonomy,
                                                        dependency_lookup_allowed=dependency_lookup_decision(cfg).allowed))
    started = time.monotonic()
    try:
        result = await run_self_correction_loop(
            llm=llm, worktree_path=clone, validator=validator, files_in_scope=tracked, writable_files=tracked,
            compile_error_output=TASK, active_code_context="", max_turns=max_turns)
    finally:
        await llm.llm.aclose()
    loop_seconds = round(time.monotonic() - started, 1)

    # Independent final verification: a fresh validator, every tracked file, after the loop has ended.
    final = PolymorphicValidator(clone, original_workspace_path=clone, autonomy_cfg=cfg.autonomy,
                                 dependency_lookup_allowed=dependency_lookup_decision(cfg).allowed).run_compile_check(tracked)
    changed = sorted(line[3:] for line in _git(clone, "status", "--porcelain").splitlines())
    identity_ok = (set(changed) == set(result.written_revisions)
                   and all(file_raw_digest(os.path.join(clone, p)) == rev for p, rev in result.written_revisions.items()))
    # A failed check may lack evidence: the Spring XML refusal drops its Maven run's evidence (SPRING-XML-REFUSAL-EVIDENCE-001).
    contained = bool(execution_evidence(final)) and all(c["execution_evidence"] for c in validator.checks if c["success"])
    verdict = "PASS" if (result.resolved and final.get("success") and identity_ok and changed and contained) else "FAIL"

    with open(os.path.join(workdir, "conversation.json"), "w", encoding="utf-8") as fh:
        json.dump(llm.exchanges, fh, indent=1, default=str)
    with open(os.path.join(workdir, "diff.patch"), "w", encoding="utf-8") as fh:
        fh.write(_git(clone, "diff"))
    summary = {
        "verdict": verdict, "loop_resolved": result.resolved, "turns_used": result.turns_used, "loop_seconds": loop_seconds,
        "model_calls": len(llm.exchanges), "tools_called": [t["tool"] for t in result.transcript],
        "incidents": result.incidents, "scope_conflict_files": result.scope_conflict_files,
        "changed_files": changed, "written_revisions": result.written_revisions, "candidate_identity_ok": identity_ok,
        "every_build_check_contained": contained,
        "loop_build_checks": validator.checks,
        "independent_build_check": {"success": bool(final.get("success")), "execution_evidence": execution_evidence(final),
                                    "output_tail": str(final.get("output", ""))[-3000:]},
        "last_loop_check_tail": str(result.final_compile_output or "")[-1500:],
    }
    with open(os.path.join(workdir, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1, default=str)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", required=True, help="prepared project (only cloned, never written)")
    parser.add_argument("--start", required=True, help="starting commit of every trial")
    parser.add_argument("--config", required=True, help="the approved kriya.yaml (loaded through load_config)")
    parser.add_argument("--out", required=True, help="new evidence directory (must not exist)")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--max-turns", type=int, default=12)
    args = parser.parse_args()
    if os.path.exists(args.out):
        raise SystemExit(f"refusing: {args.out} exists")
    project_before = (_git(args.project, "rev-parse", "HEAD"), _git(args.project, "status", "--porcelain"))
    cfg = load_config(args.config)
    if not cfg.llm.capabilities.native_tool_calls:
        raise SystemExit("refusing: the bound model is not declared native-tool-call capable (capabilities.native_tool_calls)")
    os.makedirs(args.out)
    header = {"kriya": version_line(), "model": cfg.llm.model, "runtime": cfg.llm.inference_runtime,
              "containment_backend": cfg.autonomy.containment_backend, "start": args.start, "max_turns": args.max_turns,
              "task": TASK}
    print(json.dumps(header, indent=1))
    results = []
    for n in range(1, args.trials + 1):
        workdir = os.path.join(args.out, f"trial-{n}")
        os.makedirs(workdir)
        summary = asyncio.run(_trial(cfg, args.project, args.start, workdir, args.max_turns))
        results.append(summary)
        print(f"trial {n}: {summary['verdict']} resolved={summary['loop_resolved']} turns={summary['turns_used']} "
              f"calls={summary['model_calls']} {summary['loop_seconds']}s changed={summary['changed_files']} "
              f"independent_check={summary['independent_build_check']['success']} identity={summary['candidate_identity_ok']} "
              f"contained={summary['every_build_check_contained']}")
    unchanged = project_before == (_git(args.project, "rev-parse", "HEAD"), _git(args.project, "status", "--porcelain"))
    with open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump({"header": header, "trials": results, "prepared_project_unchanged": unchanged}, fh, indent=1, default=str)
    passed = sum(r["verdict"] == "PASS" for r in results)
    print(f"PASS {passed}/{len(results)}; prepared project unchanged: {unchanged}; evidence: {args.out}")
    return 0 if unchanged else 2


if __name__ == "__main__":
    sys.exit(main())

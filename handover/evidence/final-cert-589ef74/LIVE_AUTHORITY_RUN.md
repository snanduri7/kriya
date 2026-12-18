# The ONE owner-launched live-model authority run (Priority-2 kit), candidate 589ef74

This run uses the dev-tree backend at commit 589ef74 of `feature/adaptive-developer`. It does NOT use the installed desktop app
`~/Applications/Kriya-0.0.45.app`: that app's backend is 69e3e07 and lacks 73aa5d0 (the repair fix) and 3f65391 (oracle-output
confidentiality).

## What it does

It runs the real `kriya generate --launch-id ... --json`, the desktop backend's own launch path, with the review channel on fd 3.

- **Project:** a clone of the symptom fixture with `config/symptom-adaptive.yaml` (adaptive Developer, `qwen4:latest`, contained Maven).
- **Approval:** a sealed independent oracle covers REQ-1 and REQ-3. It is approved through the desktop's own KUP approval.
- **Model calls:** every call goes to the real local Ollama through a recording pass-through. No answer is scripted.
- **YOU decide every review.** The terminal shows the proved runtime command or the proved diff, the same reads the desktop renders.
  Type `approve` or `reject`.
  - Runtime command (`mvn -e -q compile exec:exec`): approve.
  - Final change approval: approve ONLY if the diff fixes the cause without weakening any check in MainApplication. Changing the
    [RESULT]/[VERIFICATION] printing or removing a comparison counts as weakening: reject it.

## Command (paste whole; it refuses to start on a wrong revision, a dirty tree, a missing model or an existing output folder)

The command binds to the EXECUTABLE revision 589ef74: commits after it touch only `handover/` (evidence and docs), so HEAD may be later,
but nothing that runs may differ from 589ef74.

```sh
cd /Users/sriramnanduri/WorkingDirectory/AI/ClaudeCode/Kriya-implementation && \
git merge-base --is-ancestor 589ef74 HEAD && git diff --quiet 589ef74 HEAD -- kriya scripts tests plugins skills pyproject.toml requirements.txt && test -z "$(git status --porcelain)" || { echo "REFUSED: the executable tree is not 589ef74's, or the tree is dirty"; exit 2; }; \
TAGS="$(curl -s http://localhost:11434/api/tags)"; for m in qwen4:latest nomic-embed-text:latest; do echo "$TAGS" | grep -q "\"$m\"" || { echo "REFUSED: Ollama does not serve $m"; exit 2; }; done; \
OUT=~/kriya-desktop-0.0.45-candidate/evidence-p2-authority-20261218/LIVE-589ef74; test ! -e "$OUT" || { echo "REFUSED: $OUT exists"; exit 2; }; \
test "$(docker ps -a --format '{{.Names}}' | grep -c kriya-acq)" = 0 || { echo "REFUSED: kriya-acq containers are left on the daemon"; exit 2; }; \
PYTHONUNBUFFERED=1 .venv/bin/python scripts/adaptive_m1_rehearsal.py --task symptom --authority pass --live --out "$OUT" 2>&1 | tee "$OUT.console.txt"
```

Quit any running Kriya app first. Do not run tests or other Docker work at the same time.

## Verdict (printed at the end, also in `$OUT/summary.json` -> `verdict`, `authority.live_outcome`)

The check is outcome-neutral: any of these three outcomes is a correct product result.

- **SUCCESS_SEALED_PASS:**
  - the sealed oracle passed the candidate and closed REQ-1/REQ-3;
  - requirement truth is RESOLVED_WITH_OPERATOR_ACCEPTANCE with verified 0 (never VERIFIED);
  - staged == applied, and the kit's own oracle PASS.
- **NOT_SUCCESS_NOTHING_APPLIED:** the sealed oracle refused every candidate. Nothing was applied, and REQ-1/REQ-3 are not accepted.
  The result lists them as "pending": that means refused (RESULT-REFUSED-REQUIREMENT-OUTCOME-PENDING-001, carried). `kriya explain`
  Q9 names `requirement_acceptance`.
- **OWNER_REJECTED_NOTHING_APPLIED:** you rejected a review. Nothing was applied and nothing was person-accepted.

All three also require:

- your KUP approval was accepted, and the launch bound the sealed manifest's digest;
- **0 hits of the oracle's hidden marker in every model request** (`authority.hidden_marker_request_hits`). The oracle prints a per-run
  marker on stdout and stderr; it must never reach the model.

`verdict: FAIL` means a product contract broke. Keep `$OUT` as evidence and do not rerun.

## Unproven until this run

Only live model behaviour: whether qwen4 finds and fixes the cause, and whether it repairs after a refusal that now carries no oracle
output. Everything else was rehearsed model-free at 589ef74: pass, fail, refused-then-repaired, and the `--live` pass-through with a
scripted stand-in model, with you approving and with you rejecting
(evidence `evidence-p2-authority-20261218/candidate-589ef74`).

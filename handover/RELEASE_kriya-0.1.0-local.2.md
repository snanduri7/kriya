# Release record: kriya-0.1.0-local.2 (Kriya desktop 0.0.49)

**Status:** verified **local macOS release**. It is ad hoc signed for the release Mac and not notarized. It is not a public or distributable
release: no GitHub release exists and no binary was published.

- Approved by the owner on 2026-12-19 ("GO - KRIYA 0.1.0 LOCAL RELEASE 2 + PRIVATE REMOTE BACKUP").
- It follows the precedent of `kriya-0.1.0-local.1` (d3b2b7b).

## Identity

| Item | Value |
|---|---|
| Tag | `kriya-0.1.0-local.2`, annotated, tag object `fc56d8ecee24c17abd9957dd2ed5b71638c2043b`, on commit `18129d40edba762e724efe11ace44dd059cec5a9` |
| Tagged commit | `18129d4` on `feature/adaptive-developer`: the pin commit (`ui/standalone/backend/runtime.lock.json` + app version 0.0.49) |
| Certified backend revision | `15cf14c175141a192948d0b3949337a65ccb9014`, git tree `693d1b882fe729c2af6f3fdc4c876d289fa546f9` |
| Byte identity | `git diff 15cf14c 18129d4 -- kriya scripts tests plugins skills pyproject.toml requirements.txt` is empty |
| Desktop app | `~/Applications/Kriya-0.0.49.app`, CDHash `235d9f7d6132af66382a6ba40019b5c5d5e2773a`, signature ad hoc |
| Backend wheel | `kriya-0.1.0-py3-none-any.whl`, sha256 `af7b83ffb567e5a5fb72dd343097d749690f2951ce02ede05065cd1320a4d23f` |
| Backend wheel build | built from the clean clone `~/kriya-backend-15cf14c`, `KRIYA_BUILD_REQUIRE_CLEAN=1`, `_build_info` dirty=false |
| Bundled backend manifest | `BACKEND_MANIFEST.json`, sha256 `832396dd32d1cf59ce47ef029e1347c4d7052cd61e5a6b73181089957506dd16` |
| Bundled backend contents | 13768 files, files_sha256 `a7de9445…`; Python 3.14.10 |
| Pinned build inputs | `~/kriya-desktop-0.0.15-candidate/inputs`, unchanged since 0.0.48 |
| UI source | unchanged since `ce77d8f` (0.0.48) |
| Runtime | Ollama `qwen4:latest` (Developer and all roles in the verified runs); embeddings `nomic-embed-text:latest` |

### Artifacts

The artifacts are in `~/kriya-desktop-release-0.1.0-local.2/artifacts/`, with the inventory `SHA256-artifacts.txt`:

```
a4cc4f29514f0dd053aa8ea60adde5b777a0f36d878988f76aeb5f590174ce5b  Kriya-0.0.49.app.zip
af7b83ffb567e5a5fb72dd343097d749690f2951ce02ede05065cd1320a4d23f  kriya-0.1.0-py3-none-any.whl
832396dd32d1cf59ce47ef029e1347c4d7052cd61e5a6b73181089957506dd16  BACKEND_MANIFEST.json
ed21de50312d56084d84fcca3a613014d6a4dfb6903a98b08b184574d3f28fdd  IDENTITY-0.0.49-candidate.txt
```

How each artifact was verified against its source:
- **App archive:** created with `ditto -c -k --keepParent` from the installed app. Extracted again, it has CDHash `235d9f7d…`, passes
  `codesign --verify --deep --strict`, reports its bundled backend as `Kriya 0.1.0 (commit 15cf14c, tree 693d1b882fe7)`, and its manifest
  is byte-identical to the artifact manifest.
- **Wheel:** its sha256 equals the `runtime.lock.json` pin at `18129d4`.
- **Manifest:** its sha256 equals the value the packager reported.

The installed app was not modified. Nothing was rebuilt for this release.

## Certification chain

1. **Full suite at 15cf14c:** 24268 passed, 0 failed, 0 errors. Against the 589ef74 ledger, 0 are still red and 0 are new.
   The two named environment skips are listed in `handover/FINAL_CERTIFICATION_cert-final-blockers.md`.
2. **Authority-kit rehearsals at 15cf14c:** 5/5 PASS, model-free. The cases were: pass, fail, refused-then-repaired, and the `--live`
   pass-through with approve and with reject.
3. **Live sealed-authority run R2:**
   - Owner-launched, launch `20261219T044959-9d74f867`, outcome **SUCCESS_SEALED_PASS**.
   - The sealed independent oracle passed.
   - Requirements: 5/5 RESOLVED_WITH_OPERATOR_ACCEPTANCE (verified 0). Staged == applied.
   - **0 hidden-marker hits** in all 29 model requests.
   - The fix: one line in `Protocol.java` removing `transient` from `body`.
   - Evidence: `~/kriya-desktop-0.0.45-candidate/evidence-p2-authority-20261218/LIVE-15cf14c-r2`.
   - Run 1 (`LIVE-15cf14c`) is kept as evidence. Its first review expired unanswered after 3600 s, so it has no verdict and nothing was applied.
4. **Bundled-backend rehearsal in Kriya-0.0.49.app:**
   - The model was scripted. The kit drove the app's own bundled launcher.
   - Launch `20261219T051021-667b96d0`: PASS (sealed oracle PASS, kit oracle exit 0, 0 hidden-marker hits).
5. **GUI and live-model run in Kriya-0.0.49.app:**
   - Owner-launched, launch `20261219T052244-d73eae17`, build 15cf14c, 578 s, **SUCCESS / COMMITTED**.
   - All 27 model calls went to `qwen4:latest`, with no fallback.
   - All 3 reviews (plan, runtime command, final change) were approved by the owner over the review channel before expiry.
   - Staged == applied. `MainApplication.java` is pristine. There were no refused operations and no tool errors.
   - **Independent `oracle_symptom.sh`: `[ORACLE] PASS`** (mvn test 0, application 0, `[RESULT] PASS`, `[VERIFICATION] PASS`).

## Known limitations carried

These are all OPEN in `handover/BACKLOG_REGISTRY.csv`. This release closes and reclassifies none of them.

| Id | Priority | Limitation |
|---|---|---|
| CONTAINER-ACQ-PROXY-LEFT-RUNNING-ORIGIN-UNKNOWN-001 | P2 | A SIGKILL during dependency acquisition can leave the `kriya-acq-proxy` container and network running; remove them with `docker rm`. Owner ruling: no PID sweeper or lease framework. |
| RESULT-APPROVAL-EXPIRY-REPORTED-AS-DECLINED-001 | P2 | A review left unanswered for 3600 s is reported as `REQUIRED_RUNTIME_VERIFICATION_DECLINED`. The launch record correctly says EXPIRED/timeout. The run fails closed with nothing applied. |
| LIVE-KIT-HOST-WAITS-AFTER-KRIYA-EXIT-001 | P3 | The terminal test kit keeps waiting after Kriya exits, then fails with `BrokenPipeError`. The kit is affected; the product is not. |
| RESULT-REFUSED-REQUIREMENT-OUTCOME-PENDING-001 | carried | Requirements refused by the sealed check are shown as "pending". |
| Environment skips | - | Two named environment skips in the 24268-pass suite. |

Scope not covered by this release:
- The GUI run had no sealed authority. That path was proven live in R2 on the same backend bytes.
- The app is ad hoc signed and not notarized, so it runs only on this Mac.
- Approvals expire 3600 s after the review appears, and a late answer cannot resume the run.

## Backup status

- **Git remote:** `origin` is `github.com/snanduri7/kriya`. On 2026-12-19, `gh repo view` measured it as **PUBLIC** (`isPrivate: false`),
  owner and admin `snanduri7`.
- **No push was made.** The owner's GO allowed a push only to a remote verified as private.
  - The tag `kriya-0.1.0-local.2`, this record and `feature/adaptive-developer` exist only locally.
  - `kriya-0.1.0-local.1` was never pushed either.
  - The remote has only `main`.
- **Binary backup is OUTSTANDING.** No approved private artifact destination is configured. The artifacts are kept locally only, in
  `~/kriya-desktop-release-0.1.0-local.2/artifacts/`.

## 0.0.50 work queue (not started; nothing here is part of 0.0.49)

1. **RESULT-APPROVAL-EXPIRY-REPORTED-AS-DECLINED-001 (P2), the approved first item.**
   - **Design:** add an optional `reason_code` to `RuntimeCommandDecision` (`kriya/policy/approval.py`). Fill it in where a not-approved
     runtime decision is built:
     - `policy.approval.ask`;
     - `kriya/control/launch_approval.await_runtime_decision` / the review port `decision(...)`;
     - the terminal path in `kriya/cli.py`.
   - Keep the reason on the run state and use it only to choose the wording in `_raise_if_required_runtime_verification_declined`
     (`kriya/workflow/runtime_verification.py`).
   - **Unchanged:** approval is decided solely by `approved_fingerprint`. The failure type, the `REQUIRED_RUNTIME_VERIFICATION_DECLINED`
     code and the STOP_ENVIRONMENT strategy stay the same. An explicit reject keeps today's exact message, so its stored test snapshots
     stay the same.
   - **Proof:** focused contract tests on the expired, host-gone, rejected and channel-failed paths. A deliberately broken version that drops
     the reason must fail them. Then a new wheel, 0.0.50, and a bundled rehearsal.
2. **LIVE-KIT-HOST-WAITS-AFTER-KRIYA-EXIT-001 (P3).** While a review is pending, the kit should wait on stdin, the child process and the
   review channel together. When the child exits or the review expires, it should write `summary.json` and print the verdict.
3. **CONTAINER-ACQ-PROXY-LEFT-RUNNING-ORIGIN-UNKNOWN-001 (P2).** Investigate only if it is shown to be a release-critical safety or
   durability failure (owner ruling 2026-12-19). The sweeper stays not approved.
4. **Distribution prerequisites** (owner decision): Developer ID signing and notarization; a private remote and a private binary backup
   destination.

# Kriya kriya-0.1.0-local.1 - launch guide (CLI and desktop)

Local release candidate. Not production-certified: the full pytest suite (about 3 h 25 min) is deferred, two known pre-existing
test failures stay open (KUP-STDIO-PREFLIGHT-GOLDEN-DRIFT-001; the tests/test_s19p1b_residuals.py trust test), and
MR-PROTECTED-BUILD-DEFINITION-001 is open. Every command below was run against this checkout on 2026-11-27 unless it is marked
"model-dependent" (it starts correctly; its outcome depends on the live model).

`$K` below means `<checkout>/.venv/bin/kriya`. `<checkout>` is the release checkout (the merged `main`).

## 0. Prerequisites

| What | Check |
|---|---|
| Python 3.12+ venv with Kriya installed from the lock | `cd <checkout> && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/pip install -e .` |
| Ollama serving the qualified models | `curl -s localhost:11434/api/tags` lists `qwen3-coder:30b-kriya-60a16193a400` (digest `f3cbb8f2...`), `qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb` (fallback), `nomic-embed-text:latest` (embeddings) |
| Docker Desktop running (all builds/tests run contained, network denied; dependency acquisition registry-only) | `docker info` |
| Toolchain images present (Kriya never pulls them for you) | `docker image ls maven` shows `maven:3.9-eclipse-temurin-<N>` for the project's Java version (8/11/17/21); `docker pull maven:3.9-eclipse-temurin-11` if missing |
| Node + desktop dependencies | `cd <checkout>/ui && npm install` (pinned by package-lock.json) |

## 1. Start the CLI

```bash
cd <checkout>
.venv/bin/kriya --help          # every command
.venv/bin/kriya --version
.venv/bin/kriya doctor          # directories + model/embedding connectivity
```

## 2. Start the desktop (Electron cockpit) on the real backend

```bash
cd <checkout>/ui && npm run build:cockpit -w @kriya-ui/standalone
```

Settings file: `~/Library/Application Support/@kriya-ui/standalone/kriya-ui-settings.json` (or `<dir>/kriya-ui-settings.json` with
`--user-data-dir=<dir>`). Set `"kriyaExecutable": "<checkout>/.venv/bin/kriya"` and leave `"configDirectory": null` (your HOME; it must
NOT be a project folder - the project's own kriya.yaml is approved in the app, step 7).

```bash
KRIYA_UI_ALLOW_REAL_KRIYA=1 node <checkout>/ui/standalone/mac-app.mjs start            # default settings directory
KRIYA_UI_ALLOW_REAL_KRIYA=1 node <checkout>/ui/standalone/mac-app.mjs start --user-data-dir=<dir>
```

`KRIYA_UI_ALLOW_REAL_KRIYA=1` is the D-9 switch of the development build (lifted by the owner for this release qualification); without it the
dev build talks to the fixture stand-in. The trust strip shows Git / Config / Model / Security.

## 3. Select or confirm the model

The model is the project's `kriya.yaml` (`llm.model`, `llm_chain` fallback, `embedding.model`); changing it requires a new configuration
approval. Release configuration: `~/kriya-release-local1/harness/template.b1run11.kriya.yaml` (the accepted production profile; the release
scripts render it with autonomy.mode human-in-the-loop).

```bash
.venv/bin/kriya model status        # each role's model and exact runtime (run in the project folder)
.venv/bin/kriya model fingerprint
```

Desktop: the Project page shows `✓ Ready · qwen3-coder:30b-kriya-60a16193a400`; "View readiness details" shows skills/tools/capabilities.

## 4. A simple greenfield task

Desktop: Welcome -> **New Project…** -> name -> Create project -> type the goal -> **Start Run**.

CLI (model-dependent):
```bash
mkdir hello && cd hello && git init && git commit --allow-empty -m init
cp <your approved kriya.yaml> kriya.yaml && echo kriya.yaml >> .git/info/exclude
$K authority approve --confirm           # approve this folder's protected configuration (SEC-009)
$K generate 'Create greet.py with a function greet(name) that returns "Hello, <name>!" and test_greet.py with two pytest tests for it.'
```
(Admission verified: this goal needs no external authority and reaches the first model call.)

## 5. A brownfield task

```bash
cd <your repository clone>              # clean git tree
cp <approved kriya.yaml> kriya.yaml && echo kriya.yaml >> .git/info/exclude
$K authority approve --confirm
$K analyze .                            # code index for the Developer (embedding model only)
$K generate -f goal.md [--verification-authority <manifest.json>]
```
A goal with general behaviour statements is refused before any model call (`VERIFICATION_AUTHORITY_REQUIRED`) unless an operator authority
closes them: `--verification-authority` (CLI) or the `verification_authority: {manifest, sha256}` section of the approved kriya.yaml (desktop and
CLI). The authority is bound to the exact goal bytes and the base revision. The release kit builds one with Kriya's own template:
`~/kriya-release-local1/harness/build_authority.py`.

Desktop: Open Folder… -> Project -> Review & Approve (configuration) -> paste the goal -> Start Run.

## 6. Progress and evidence

```bash
$K traces -n 10                          # finished runs (status, duration)
$K evidence show                         # attempt-evidence runs in this state root
$K evidence explain <run_id>             # the nine evidence questions per attempt
$K evidence verify <run_id>              # hash chain, blobs and seal
$K evidence leak-check <run_id> --hidden <hidden test> --public <a workspace file shown to the model>
```
Desktop: the run banner (Planning / Implementing / Verifying / Complete), the Timeline, and Runs -> Validation, Changes, Timeline, Plan,
Attempts, Evidence.

## 7. Approve / apply an exact candidate

CLI: Kriya prints the diff and asks `Do you approve applying these changes to the codebase? [y/n]`. `y` approves exactly those
bytes, `n` declines; anything else (Enter, end of input, Ctrl-C) is no decision and applies nothing. In human-in-the-loop mode the first
question comes before the contained build/tests and the authority (CLI-HITL-APPROVAL-BEFORE-VERIFICATION-001). Expect it more than once:
when the sealed authority refuses the candidate, Kriya repairs it once (PLAIN-GENERATE-FINAL-REPAIR-001: the owning unit is reopened with
the authority's output - failing test names and assertion lines, never the test source - as fenced untrusted data) and shows the repaired
change; after every gate it may ask for the complete change ("Every gate has passed on exactly these bytes"). Nothing is written unless
every gate and the authority pass on the final bytes.

Desktop: "Waiting for your approval / Kriya wants to change your project" shows the diff inline; when it has loaded, **Approve & Continue**
(or **Reject**). The same repeats for a repaired candidate and the complete change. Nothing is applied to the folder until you approve.

Kriya writes the files into the workspace; it never makes a git commit there.

## 8. Recover or inspect a failed task

```bash
$K runs status                           # read-only: crashed runs / interrupted commits ("Nothing needs recovery.")
$K runs recover                          # settle them from durable records
$K evidence candidate <run_id>           # reconstruct a run's staged (possibly rejected) candidate
$K generate --resume                     # resume the latest interrupted checkpoint (only if one exists)
```
Desktop: the failed banner explains What happened / How far it got and offers Run again, Edit goal and retry, View Details, View Kriya Log.

## 9. Clean shutdown

CLI: let the run finish; Ctrl-C at the approval prompt is "no decision" (nothing applied). Then `$K runs status`.
Desktop: ⌘Q (an active run is stopped SIGINT -> grace -> SIGKILL); then `$K runs status` in the project folder.

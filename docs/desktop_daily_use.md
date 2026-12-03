# Kriya Desktop - daily use (installed app 0.0.2, backend c4cca05)

Checked on 2026-12-03 against the installed `/Applications/Kriya.app` 0.0.2 (its source `src-ui-0.0.2`, UI b19c37c), the backend
`~/kriya-backend-c4cca05` (`Kriya 0.1.0 (commit c4cca05, tree 9d500462c95a)`) and the Scenario C live run that this setup passed
(`~/kriya-scenario-c/runs/live-20261203T113250Z`, Kriya run `20261203T171451-9a2a4f8a`, independent acceptance ACCEPTED).
Anything the app cannot do is said so; nothing here describes UI that does not exist.

## 1. Before you start

| Needs | Check |
|---|---|
| Ollama 0.40.19 running, with `qwen3-coder:30b-kriya-60a16193a400` (Developer/Planner), `qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb` (fallback), `nomic-embed-text:latest` | `ollama --version`, `ollama list` |
| Docker running (builds, tests and the app run in containers: contained execution is required) | `docker info` |
| Java 17 and Maven on the PATH (for running the result yourself) | `java -version`, `mvn -v` |
| The app points at the c4cca05 backend | section 2 |

## 2. Which backend the app runs, and switching it

The app does not contain Kriya: it runs the `kriya` command named in its settings file
`~/Library/Application Support/@kriya-ui/standalone/kriya-ui-settings.json` (`kriyaExecutable`). **Settings shows this path
read-only** ("Managed by the host / operator; not editable here") - change it only with the script below, with Kriya quit:

```bash
bash ~/kriya-scenario-c/kit/c_backend_switch.sh candidate   # -> ~/kriya-backend-c4cca05/venv/bin/kriya        (qualified, current)
bash ~/kriya-scenario-c/kit/c_backend_switch.sh release     # -> ~/kriya-desktop-release-0.1.0-local.1/venv/bin/kriya (rollback, d3b2b7b)
```

The script refuses while Kriya runs, checks the file's shape, the current path and the target's commit/tree, keeps a timestamped
backup next to the file, changes only that one key and verifies the result. Identity at any time:
`~/kriya-backend-c4cca05/venv/bin/kriya --version`.

## 3. Open Kriya and a Maven project

1. Open Kriya from Finder: **Applications -> Kriya** (not from a terminal: a terminal launch inherits that shell's environment).
2. **Open Folder...** and choose the Maven project (the folder with `pom.xml`), or **New Project** to have Kriya create an empty folder.
3. **Configuration.** Put the qualified profile in the project BEFORE opening it:
   ```bash
   cp ~/WorkingDirectory/AI/ClaudeCode/Kriya-implementation/docs/templates/kriya.local-qualified.yaml <project>/kriya.yaml
   ```
   Why: the app's **Create Project Configuration** writes Kriya's packaged defaults, whose model `qwen3-coder:30b` is not installed
   here and whose budget (900 s) and context window (32768) are not what was qualified. The template is the Scenario C live
   configuration minus its hidden oracle and run-specific paths (validated with the real loader and a configuration approval).
   Kriya never overwrites an existing `kriya.yaml`.
4. **Project -> Configuration approval -> Review & Approve**: read the protected settings (model servers, workflow mode,
   containment, network), **Continue to Approval...**, then the macOS **Approve Configuration** prompt. Any later edit of those
   settings asks again.
5. Readiness must read **Configuration approved** and **Ready** with model `qwen3-coder:30b-kriya-60a16193a400`. A blocker is
   shown with its reason; fix the cause (for example Ollama or Docker not running) and **Check again**.

## 4. Skills (what exists today)

- **Where they come from.** The backend ships a verified library (in its venv `site-packages/skills`): `ignite-java17`
  (verified, Ignite 2.18.0), `qpid` (verified, Qpid Broker-J embedded + qpid-jms), `binary-wire-protocol` (verified),
  `activemq-artemis` (UNVERIFIED). With the template (default `skills.load_global: true`) every project sees them, plus the
  project's own skills. The shipped `ignite-java17` is byte-identical to the one Scenario C qualified (digest 41221613...).
- **How one is chosen.** Automatically, per run: a skill applies when the goal names it or one of its tags (for example
  "Apache Ignite 2.18.0", "Qpid"), or when one of its tags names a dependency or framework found in the project (for example
  `ignite-core` in `pom.xml`). Its rules then go into every Developer request (Scenario C: 6/6 requests, all 44 rules).
- **In the app.** The **Skills** page lists the skills this project resolves, with provenance and digest, **read-only**. A run's
  **Overview** capability strip shows which skills were actually used (Skills: USED ...). There is **no** way in the app to add, remove, enable, disable or pin
  a skill for a project, or to see before Start Run which skills will apply.
- **Adding or changing skills** is terminal-only: `kriya skills list | show | readiness | gaps | create | approve | promote |
  unverify` (run in the project folder).

## 5. Run a goal

1. Type or paste the goal into the empty goal box and press **Start Run**. Name the technologies and versions you need (this
   is also what selects skills).
2. **"Kriya wants to change your project"**: wait for the diff to load, read it, **Approve & Continue** only if it is what the
   goal asks, otherwise **Reject**.
3. **Verifier semantic review** (per generated test): **Expectation is valid...** only if the assertions are what the goal
   requires; **Expectation is invalid...** makes Kriya regenerate that test once; **Cannot decide** stops for review. If the card
   says *The request changed while you were reviewing it*, read it again before deciding.
4. **Runtime command review**: read the exact command (for Maven projects normally `mvn ... exec:exec`), **Continue to Run
   Approval...**, then the macOS confirmation. Reject anything that is not a run of this project.
5. **Cancel Run** stops a run at any time. If a cancelled or failed run left the folder not clean, the run's card offers
   **Recover Project** (Kriya's `runs recover`, after a native confirmation).

## 6. Results and evidence

**Runs** lists every run of this project. A run shows: **Overview**, **Changes** (every file change), **Verification** (compile,
tests, runtime run, final requirements), and under details **Context**, **Plan**, **Attempts**, **Forensic Evidence**; the
drawer has **Build**, **Tests**, **Git**, **Raw Events**; the side panel has **Timeline** and **WHY**; the header strip is
**Trust**. **Open in Editor** / **Open in Finder** open the project.

Terminal equivalents (in the project folder): `kriya evidence verify <run_id>`, `kriya evidence explain <run_id>`.

## 7. Project changes are not Git commits

"COMMITTED" in Kriya means the approved change was **applied to your working tree**. Kriya does not create a Git commit in your
project (owner policy: no automatic commit). Review with `git status` / `git diff`, run it yourself
(`mvn -q test`, `mvn -q compile exec:exec -Dexec.mainClass=<main class>`), and commit yourself.

## 8. Restart, troubleshooting, where things are

| Situation | Do |
|---|---|
| Start Run refused, folder not clean after a crash or power loss | Use **Recover Project** if offered; otherwise in the folder `~/kriya-backend-c4cca05/venv/bin/kriya runs recover` |
| `STATE_DIRECTORY_NOT_OBSERVABLE` or no run history shown | The app must run with the default state: `launchctl getenv KRIYA_STATE_DIR` must print nothing; quit and reopen from Finder |
| Readiness not Ready | Start Ollama / Docker, check `ollama list` has the models above, **Check again** |
| App points at the wrong backend | Section 2 |
| Normal restart | Quit with Cmd-Q (leaves the folder clean), reopen from Finder |

- Run state and evidence: `~/.kriya/state` (per run: `attempt-evidence/<run_id>`); configuration approvals: `~/.kriya/authority`;
  logs: `~/.kriya/logs`; app settings: the file in section 2.
- Run history belongs to the state directory, not the project folder: a different `KRIYA_STATE_DIR` shows a different history.

## 9. Known limits (open production items)

- No in-app skill selection, pinning or pre-run preview (section 4).
- Create Project Configuration writes an unqualified profile (section 3).
- The one repair after a refused final verification has no reserved time budget (`CLI-LIVE2-FINAL-REPAIR-RESERVE-001`).
- Multi-repo build-definition policy is undecided (`MR-PROTECTED-BUILD-DEFINITION-001`): do not use **Multi-repo** for production.
- Without a hidden oracle (your own projects), acceptance is Kriya's gates plus your reviews; read the runtime expectation
  carefully (`STAGE-B-OBS-2-RUNTIME-EXPECTATION-ACCEPTS-EQUALS-FALSE-001`).

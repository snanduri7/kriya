# Kriya Desktop - daily use (app 0.0.4, bundled backend e754519)

Checked on 2026-12-03 against **Kriya 0.0.4 installed as `/Applications/Kriya.app`** (source 4bf3a58, CDHash e41e5d1c; its bundled
backend `Kriya 0.1.0 (commit e754519, tree 8ebc623b6c46)`), the owner's GUI acceptance of 0.0.4 (DESKTOP-SELF-CONTAINED-001, all PASS)
and the earlier onboarding smoke (DESKTOP-ONBOARDING-001). The models and containment are those the Scenario C
live run qualified (`~/kriya-scenario-c/runs/live-20261203T113250Z`, Kriya run `20261203T171451-9a2a4f8a`, independent acceptance
ACCEPTED, on backend c4cca05).
Anything the app cannot do is said so; nothing here describes UI that does not exist.

## 1. Before you start

| Needs | Check |
|---|---|
| Ollama 0.40.19 running, with `qwen3-coder:30b-kriya-60a16193a400` (Developer/Planner), `qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb` (fallback), `nomic-embed-text:latest` | `ollama --version`, `ollama list` |
| Docker running (builds, tests and the app run in containers: contained execution is required) | `docker info` |
| Java 17 and Maven on the PATH (for running the result yourself) | `java -version`, `mvn -v` |
| The app points at the e754519 backend | section 2 (Settings shows it) |

## 2. Which backend the app runs

**From app 0.0.4 Kriya carries its own backend** (`Kriya.app/Contents/Resources/kriya-backend`: Python 3.14.10 and the accepted Kriya
backend, e754519). No Python, Homebrew, virtualenv or settings-file editing is needed. At every launch the app checks the bundle before it
runs anything - its code signature, the manifest digest in the signed Info.plist, every bundled file, then the backend's own identity - and
refuses with the reason if anything differs. **Settings -> This computer** shows the backend source:

- **bundled with Kriya** - the default whenever no backend is set on this computer;
- **set on this computer** (an operator override, the `kriyaExecutable` setting, e.g. from earlier versions) - it always wins, unchanged.
  **Use the Bundled Backend** clears it: macOS asks you to confirm, the settings file is backed up next to itself
  (`kriya-ui-settings.json.before-bundled-<time>`), and Kriya restarts on the bundled backend. Refused while a run is in progress.

**Rollback to the previous app** (exceptional; Kriya quit): `bash ~/kriya-backends/install_desktop.sh rollback` moves 0.0.4 aside, puts
the preserved 0.0.2 (`~/kriya-desktop-rollback/Kriya-0.0.2.app`, verified by its code signature) back as `/Applications/Kriya.app`, and
- because 0.0.2 has no bundled backend - points the setting back at the e754519 venv. `install_desktop.sh status` shows what is installed;
`install_desktop.sh install` re-installs the accepted 0.0.4 (and nothing else). An app without a bundled backend (0.0.2, the staged 0.0.3)
shows "no Kriya executable" while the bundled backend is selected.

Operator override (Kriya quit) - a Terminal script that also accepts the bundled state:

```bash
bash ~/kriya-backends/switch_backend.sh e754519   # override: the e754519 venv (same Kriya as bundled in 0.0.4)
bash ~/kriya-backends/switch_backend.sh c4cca05   # the Scenario C backend (no project.recommendation)
bash ~/kriya-backends/switch_backend.sh release   # rollback: ~/kriya-desktop-release-0.1.0-local.1 (d3b2b7b)
```

## 3. Open Kriya and a Maven project

1. Open **Kriya** by double-clicking it in the Applications folder (Finder). Spotlight and Launchpad may pick another copy: many kept
   builds share the bundle id (`~/Applications/Kriya-0.0.4.app` is the same accepted artifact; the preserved 0.0.2 and the release-kit
   builds are not; other old builds were moved, unchanged, to `~/kriya-app-archive.noindex`, which Spotlight skips). The installed app shows **Backend source: bundled with Kriya** in Settings. Nothing is pinned in the Dock; if
   you pin Kriya, do it from the running app opened in Applications. Only one Kriya runs at a time. **Settings -> This computer** shows the
   backend, whether the model server answers and whether the recommended models are qualified here.
2. **Open Folder...** and choose the Maven project (the folder with `pom.xml`), or **New Project** to have Kriya create an empty folder.
3. **Configuration.** A folder without a `kriya.yaml` shows the **Configure this project** card: the model, fallback, qualification on
   this computer, containment, time budget, Skills and (under the disclosure) the exact file Kriya will write. **Create Project
   Configuration** writes Kriya's qualified local profile, and only when its models are QUALIFIED on this computer now (otherwise the
   button is disabled with the reason and **Check again**). Kriya never overwrites an existing `kriya.yaml`.
   Until then the folder reads **Cannot start** (`MODELS_NOT_QUALIFIED`) whenever the built-in default models (`qwen3-coder:30b`, not
   installed here) are not qualified; with qualified defaults it would be Ready without setup.
4. **Project -> Configuration approval -> Review & Approve**: read the protected settings (model servers, workflow mode,
   containment, network), **Continue to Approval...**, then the macOS **Approve Configuration** prompt. Any later edit of those
   settings asks again.
5. Readiness must read **Configuration approved** and **Ready** with model `qwen3-coder:30b-kriya-60a16193a400`. A blocker is
   shown with its reason; fix the cause (for example Ollama or Docker not running) and **Check again**.

## 4. Skills (what exists today)

- **Where they come from.** The backend ships a verified library (in its venv `site-packages/skills`): `ignite-java17`
  (verified, Ignite 2.18.0), `qpid` (verified, Qpid Broker-J embedded + qpid-jms), `binary-wire-protocol` (verified),
  `activemq-artemis` (UNVERIFIED). With the qualified profile (it has no `skills` section, so `skills.load_global: true`) every project sees them, plus the
  project's own skills. The shipped `ignite-java17` is byte-identical to the one Scenario C qualified (digest 41221613...).
- **How one is chosen.** Automatically, per run: a skill applies when the goal names it or one of its tags (for example
  "Apache Ignite 2.18.0", "Qpid"), or when one of its tags names a dependency or framework found in the project (for example
  `ignite-core` in `pom.xml`). Its rules then go into every Developer request (Scenario C: 6/6 requests, all 44 rules).
- **In the app.** The **Skills** page lists the skills this project resolves, with provenance and digest, **read-only**. A run's
  **Overview** capability strip shows which skills were actually used (Skills: USED ...). There is **no** way in the app to add, remove, enable, disable or pin
  a skill for a project (`DESKTOP-SKILL-SELECTION-001`). The **Configure this project** card lists the installed Skills the folder
  would see; which of them apply is decided per run.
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
| Start Run refused, folder not clean after a crash or power loss | Use **Recover Project** if offered; otherwise in the folder `~/kriya-backend-e754519/venv/bin/kriya runs recover` |
| `STATE_DIRECTORY_NOT_OBSERVABLE` or no run history shown | The app must run with the default state: `launchctl getenv KRIYA_STATE_DIR` must print nothing; quit and reopen from Finder |
| Readiness not Ready | Start Ollama / Docker, check `ollama list` has the models above, **Check again**. `MODELS_NOT_QUALIFIED` on a folder without configuration: **Create Project Configuration** |
| App points at the wrong backend | Section 2 |
| Normal restart | Quit with Cmd-Q (leaves the folder clean), reopen Kriya from Applications |

- Run state and evidence: `~/.kriya/state` (per run: `attempt-evidence/<run_id>`); configuration approvals: `~/.kriya/authority`;
  logs: `~/.kriya/logs`; app settings: the file in section 2.
- Run history belongs to the state directory, not the project folder: a different `KRIYA_STATE_DIR` shows a different history.

## 9. Known limits (open production items)

- No in-app skill selection, pinning or pre-run preview (section 4).
- The bundled backend is signed ad hoc for this Mac only (integrity, not publisher identity); other Macs need Developer ID signing and
  notarization and the licence notices in `DESKTOP-DISTRIBUTION-LICENSING-001` (owner deferred). Choosing an operator override still needs Terminal (section 2); the app can only clear one.
- The bundle carries the whole lock, dev tools included (`BUNDLE-RUNTIME-TRIM-001`, deferred by the owner).
- Terminal `kriya generate` in a folder without configuration, or a minimal `kriya.yaml` without a runtime profile, still runs the
  unqualified built-in defaults (`QUAL-POLICY-UNCONFIGURED-BYPASS-001`); use the app or a project configured by it.
- The one repair after a refused final verification has no reserved time budget (`CLI-LIVE2-FINAL-REPAIR-RESERVE-001`).
- Multi-repo build-definition policy is undecided (`MR-PROTECTED-BUILD-DEFINITION-001`): do not use **Multi-repo** for production.
- Without a hidden oracle (your own projects), acceptance is Kriya's gates plus your reviews; read the runtime expectation
  carefully (`STAGE-B-OBS-2-RUNTIME-EXPECTATION-ACCEPTS-EQUALS-FALSE-001`).

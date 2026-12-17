"""ADAPTIVE-DEVELOPER-001 M1 Checkpoint A: the model-free rehearsal of the EXACT live path, before the one desktop live run.

What is real: ``kriya generate`` (the composition the desktop backend runs) from the project folder; the live folder's own kriya.yaml
(~/delete/10/test, read-only) with ``developer_mode: adaptive``; configuration authority (an approval in an isolated store); runtime
admission and model qualification against the REAL local runtime's identity (only /api/version, /api/tags and /api/show are forwarded:
identity reads, no inference); the Planner parse; every gate in OCI containment (Maven compile, the Spring XML class check, the runtime
verification that runs the application); the DESKTOP launch (``kriya generate --launch-id ... --json``, the goal on stdin, the private review
channel at fd 3 driven by the host side tests/_review_channel_host.py uses: every review the person would see is presented and approved,
including the final approval that accepts the judgment-verified requirements); the governed commit.

What is scripted (the model): a loopback native-API server answers every /api/chat. The Planner, Skill Conflict Checker, Run Verification
Judge and Reviewer get the sealed answers of live run 20261214T151559-4dc96b32 (byte for byte, tests/fixtures); the grader answers PASS only
when the real captured application output shows the node stopped cleanly; the adaptive Developer's tool conversation is scripted
(observe -> read -> patch -> check -> done) and its patch is computed from the project's real bytes - or, with --developer-replay, it is
the SEALED answers of a live conversation replayed byte for byte in order (ADAPTIVE-COMPLETION-001: live run 20261214T201414-362d9aff,
16 turns, never a completion request); a request past the sealed answers is a violation. Embeddings are answered with
deterministic vectors (no embedding model runs). /api/ps reports the live served context (65536).

A pipeline Developer request, an unknown role or a missing tool conversation is recorded as a violation and fails the rehearsal.

Usage:  .venv/bin/python scripts/adaptive_m1_rehearsal.py --out <new dir> [--developer-replay tests/fixtures/adaptive_m1/<sealed>.json]

ADAPTIVE-DEVELOPER-002 (M1 Checkpoint C) adds two task profiles on the same path (``--task``):
- ``symptom``: the 0.0.45 symptom-only fixture (a git repo whose application compiles and passes its tests but fails at run time with only a
  symptom); the Planner answer is scripted (one unit, the three Java files); the Developer conversation (scripted) uses the offered search
  tool, reads, patches, runs the application (``run_app``: the judged command under the desktop review) and rechecks; the kit's independent
  oracle (pristine verification code restored, real Maven + application run) judges the applied result.
- ``greenfield``: an EMPTY folder and the goal of live pipeline run 20261214T092035-3d3244e0; the Planner, Skill Conflict Checker, Judge and
  Reviewer answers are that run's sealed answers (tests/fixtures/adaptive_m1/greenfield_3d3244e0); each of the 8 units is one adaptive
  conversation that creates its planned files with ``write_file`` (the bytes of that run's verified result), rechecks, and the last unit runs
  the application; the kit's greenfield oracle (exact frame bytes, real broker + Ignite evidence) judges the applied result.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KIT = Path.home() / "kriya-desktop-0.0.45-candidate"
FIX = ROOT / "tests" / "fixtures"
PLANNER = (FIX / "brownfield_fix_1c95b257" / "planner_live_4dc96b32.json").read_text(encoding="utf-8")
SKILL_GAP = (FIX / "adaptive_m1" / "skill_gap_live_4dc96b32.json").read_text(encoding="utf-8")
JUDGE = (FIX / "adaptive_m1" / "judge_live_4dc96b32.json").read_text(encoding="utf-8")
GRADER_PASS = (FIX / "adaptive_m1" / "grader_pass_live_4dc96b32.json").read_text(encoding="utf-8")
REVIEWER = (FIX / "adaptive_m1" / "reviewer_live_4dc96b32.txt").read_text(encoding="utf-8")
GOAL_FILE = Path.home() / "kriya-desktop-0.0.42-candidate" / "goal-brownfield-fix-ignite-config.md"
XML = "src/main/resources/ignite-config.xml"
REAL_OLLAMA = "http://localhost:11434"
GF = FIX / "adaptive_m1" / "greenfield_3d3244e0"
PROTOCOL = "src/main/java/com/example/Protocol.java"
DEFECT, FIXED = "private final transient byte[] body;", "private final byte[] body;"
REVIEW_APPROVED = "VERDICT: APPROVED\nFINDINGS: No findings."


def _symptom_plan() -> str:
    """The scripted Planner answer for the symptom task: the known-cause plan's shape, one unit over the application's three Java files."""
    plan = json.loads(PLANNER)
    unit = plan["subtasks"][0]
    unit["description"] = ("Find why the application ends with [VERIFICATION] FAIL: Cached body mismatch and fix the cause so that "
                           "mvn -q compile exec:exec exits 0 and prints [RESULT] PASS, without weakening any verification.")
    unit["planned_files"] = [{"path": path, "action": "modify", "environment_requirements": [], "requires_capabilities": [],
                              "preserved_references": []}
                             for path in (PROTOCOL, "src/main/java/com/example/ProtocolParser.java", "src/main/java/com/example/MainApplication.java")]
    plan["global_invariants"] = [{"id": "gi1", "statement": "Apache Ignite stays at 2.18.0 and the protocol wire format is unchanged."},
                                 {"id": "gi2", "statement": "No verification in MainApplication is weakened, removed or bypassed."}]
    unit["relevant_global_invariant_ids"] = ["gi1", "gi2"]
    plan["acceptance_criteria"] = [{"id": "ac1", "description": "mvn -q compile exec:exec exits with code 0", "method": "judgment"},
                                   {"id": "ac2", "description": "the application prints [RESULT] PASS after the real JMS and Ignite round trip",
                                    "method": "judgment"},
                                   {"id": "ac3", "description": "no verification check is weakened", "method": "judgment"}]
    return json.dumps(plan)


TASKS = {
    "known-cause": {"source": str(Path.home() / "delete" / "10" / "test"), "start": "198b372", "config": None,
                    "goal": GOAL_FILE, "conversations": 1},
    "symptom": {"source": str(KIT / "symptom-fixture"), "start": "main", "config": str(KIT / "config" / "symptom-adaptive.yaml"),
                "goal": KIT / "goal-symptom-only.md", "conversations": 1, "oracle": KIT / "oracle_symptom.sh"},
    "greenfield": {"source": None, "start": None, "config": str(KIT / "config" / "greenfield-adaptive.yaml"),
                   "goal": Path.home() / "kriya-desktop-0.0.39-candidate" / "goal-spring-qpid-ignite-protocol.md", "conversations": 8,
                   "oracle": KIT / "oracle_greenfield.sh"},
}
EVIDENCE_OF_A_CLEAN_RUN = "Ignite node stopped OK"


def _git(cwd, *args):
    return subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def igfs_block(xml_text: str) -> str:
    start = xml_text.index('        <property name="gridFileSystemConfiguration">')
    end = xml_text.index("</property>\n", xml_text.index('FileSystemConfiguration">')) + len("</property>\n")
    return xml_text[start:end]


class Model:
    """The scripted model behind the loopback native API."""

    def __init__(self, out: Path, broken_xml: str, replay=None, task: str = "known-cause", pipeline: bool = False):
        self.out, self.block, self.replay, self.task = out, igfs_block(broken_xml) if task == "known-cause" else "", replay, task
        self.pipeline, self.pipeline_requests = pipeline, 0
        self.offered = []
        self.developer_requests = 0
        self.log = open(out / "model-requests.jsonl", "a", encoding="utf-8")
        self.violations, self.roles, self.lock = [], [], threading.Lock()
        self.conversations = 0

    def record(self, entry):
        with self.lock:
            self.log.write(json.dumps(entry) + "\n")
            self.log.flush()

    def answer(self, body):
        messages = body.get("messages") or []
        system = next((m.get("content") or "" for m in messages if m.get("role") == "system"), "")
        user = "\n".join(m.get("content") or "" for m in messages if m.get("role") == "user")
        first = system.splitlines()[0] if system else ""
        if self.pipeline and first.startswith("You are the Kriya Developer Agent"):
            role, message = "developer", self.pipeline_developer(system + "\n" + user)
        elif self.pipeline and first.startswith("You are the Developer agent, about to implement"):   # the read-only investigation pre-pass
            turn = sum(1 for m in messages if m.get("role") == "assistant")
            calls = [("search_code", {"query": "Cached body mismatch"}), ("find_symbol", {"symbol": "getBody"})]
            role, message = "investigation", ({"role": "assistant", "content": "", "tool_calls": [
                {"id": f"inv_{turn}", "function": {"name": calls[turn][0], "arguments": calls[turn][1]}}]} if turn < len(calls)
                else {"role": "assistant", "content": "Protocol.body is declared transient; the cached copy loses it."})
        elif body.get("tools"):
            self.offered.append([t.get("function", {}).get("name") for t in body.get("tools") or []])
            role, message = "adaptive_developer", self.developer_turn(messages)
        elif first.startswith("You are Kriya's authoritative structured Planner"):
            plan = {"known-cause": PLANNER, "symptom": _symptom_plan(),
                    "greenfield": (GF / "planner.json").read_text(encoding="utf-8")}[self.task]
            role, message = "planner", {"role": "assistant", "content": plan}
        elif first.startswith("You are the Kriya Skill Conflict Checker"):
            role, message = "skill_gap", {"role": "assistant", "content": SKILL_GAP if self.task != "greenfield"
                                          else (GF / "skill_gap.json").read_text(encoding="utf-8")}
        elif first.startswith("You are the Kriya Run Verification Judge"):
            judge = JUDGE
            if self.task == "greenfield":   # the sealed answers: run the application once it exists, otherwise nothing to run
                touched = user.split("Files this subtask should touch:", 1)[-1].split("\n\n", 1)[0]   # this unit's files, not the goal's
                judge = (GF / ("judge_run.json" if "MainApplication.java" in touched else "judge_norun.json")).read_text(encoding="utf-8")
            role, message = "run_verification_judge", {"role": "assistant", "content": judge}
        elif first.startswith("You are the Kriya Run Verification Grader"):
            passed = EVIDENCE_OF_A_CLEAN_RUN in user and (self.task == "known-cause" or "[RESULT] PASS" in user)
            role, message = "run_verification_grader", {"role": "assistant", "content": GRADER_PASS if passed else json.dumps(
                {"verdict": "FAIL", "passed": False, "reasoning": "the captured output does not show a clean start and stop", "likely_files": []})}
        elif first.startswith("You are the Kriya Conventions Extractor Agent"):   # auto-index (symptom task): the index pass's conventions
            role, message = "conventions_extractor", {"role": "assistant", "content": json.dumps(
                {"description": "Java 17 Maven application, package com.example", "instructions": "Follow the existing layout.",
                 "rules": ["Keep classes in package com.example."]})}
        elif first.startswith("You are Kriya's localization step"):   # auto-index: choose among the shown candidates (prefer Protocol.java)
            shown = [ln.split("id=", 1)[1].split(" ", 1) for ln in user.splitlines() if " id=" in ln and ln.split(".", 1)[0].isdigit()]
            pick = next((i for i, rest in shown if PROTOCOL in rest), shown[0][0] if shown else "")
            role, message = "localization", {"role": "assistant", "content": json.dumps(
                {"target_symbol_ids": [pick], "reasons": ["the cached Protocol's body is what the failing check compares"]})}
        elif first.startswith("You are the Kriya Reviewer Agent"):
            role, message = "reviewer", {"role": "assistant", "content": REVIEWER if self.task == "known-cause" else REVIEW_APPROVED}
        else:
            role, message = "UNKNOWN", {"role": "assistant", "content": "{}"}
            self.violations.append(f"unscripted role: {first[:120]!r}")
        if first.startswith("You are the Kriya Developer Agent") and not self.pipeline:
            self.violations.append("a pipeline Developer request was made in adaptive mode")
        self.roles.append(role)
        self.record({"t": time.time(), "role": role, "system_first_line": first[:160], "messages": len(messages),
                     "tools": [t.get("function", {}).get("name") for t in body.get("tools") or []],
                     "tool_messages": [{k: m.get(k) for k in ("tool_name", "content")} for m in messages if m.get("role") == "tool"],
                     "answer": message})
        return message

    def developer_turn(self, messages):
        """observe -> read -> patch -> check -> done, by the number of assistant turns already in THIS conversation."""
        turn = sum(1 for m in messages if m.get("role") == "assistant")
        if turn == 0:
            self.conversations += 1
        self.developer_requests += 1
        if self.task != "known-cause" and self.replay is None:
            calls = self.task_calls(messages)
            if turn < len(calls):
                name, args = calls[turn]
                return {"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{turn}", "function": {"name": name, "arguments": args}}]}
            return {"role": "assistant", "content": "Done: the build check of the final files passes."}
        if self.replay is not None:
            if turn >= len(self.replay):
                self.violations.append(f"a Developer request past the {len(self.replay)} sealed answers (turn {turn})")
                return {"role": "assistant", "content": "(no sealed answer)"}
            sealed = self.replay[turn]
            return {"role": "assistant", "content": sealed["content"],
                    "tool_calls": [{"id": c["id"], "function": {"name": c["name"], "arguments": json.loads(c["arguments"])}}
                                   for c in sealed["tool_calls"]]}
        calls = [("recompile", {}), ("read_file", {"filepath": XML}),
                 ("apply_patch", {"filepath": XML, "edits": [{"search": self.block, "replace": ""}]}), ("recompile", {})]
        if turn < len(calls):
            name, args = calls[turn]
            return {"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{turn}", "function": {"name": name, "arguments": args}}]}
        return {"role": "assistant", "content": "Removed the gridFileSystemConfiguration property; the build check passes."}


    def pipeline_developer(self, text):
        """--pipeline (symptom task): the pipeline Developer in its sealed answer format (4dc96b32): the fix for Protocol.java, NO_CHANGE else."""
        self.pipeline_requests += 1
        match = re.search(r'<<<KRIYA:EDIT path="([^"]+)">>>', text)
        path = match.group(1) if match else ""
        if path == PROTOCOL:
            content = ("The body field is transient, so serialization into the Ignite cache drops it.\n\n"
                       f'<<<KRIYA:EDIT path="{PROTOCOL}">>>\n<<<KRIYA:SEARCH>>>\n    {DEFECT}\n<<<KRIYA:REPLACE>>>\n    {FIXED}\n<<<KRIYA:END_EDIT>>>')
        else:
            content = f'This file is not the cause.\n\n<<<KRIYA:NO_CHANGE path="{path}">>>'
        return {"role": "assistant", "content": content}

    def task_calls(self, messages):
        """The scripted conversation of the symptom / greenfield task, computed from what THIS conversation offers (tools, creatable files)."""
        tools = self.offered[-1] if self.offered else []
        first_user = next((m.get("content") or "" for m in messages if m.get("role") == "user"), "")
        if self.task == "symptom":
            calls = [("run_app", {})] if "run_app" in tools else []
            if "search_code" in tools:
                calls.append(("search_code", {"query": "Cached body mismatch"}))
            if "find_symbol" in tools:
                calls.append(("find_symbol", {"symbol": "getBody"}))
            calls += [("read_file", {"filepath": PROTOCOL}),
                      ("apply_patch", {"filepath": PROTOCOL, "edits": [{"search": DEFECT, "replace": FIXED}]}),
                      ("recompile", {})]
            if "retest" in tools:
                calls.append(("retest", {}))
            if "run_app" in tools:
                calls.append(("run_app", {}))
            return calls
        line = next((ln for ln in first_user.splitlines() if ln.startswith("Files you may create (write_file): ")), "")
        creatable = [p.strip() for p in line.split(": ", 1)[1].split(",")] if line else []
        calls = [("write_file", {"filepath": p, "content": (GF / "files" / p).read_text(encoding="utf-8")}) for p in creatable]
        calls.append(("recompile", {}))
        if "src/main/java/com/example/MainApplication.java" in creatable and "run_app" in tools:
            calls.append(("run_app", {}))
        return calls


def serve(model: Model):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, payload: bytes, content_type="application/json", status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _forward(self, method, body=None):
            request = urllib.request.Request(REAL_OLLAMA + self.path, data=body, method=method,
                                             headers={"Content-Type": "application/json"} if body else {})
            with urllib.request.urlopen(request, timeout=30) as response:
                self._send(response.read())

        def do_GET(self):
            if self.path in ("/api/version", "/api/tags"):
                return self._forward("GET")
            if self.path == "/api/ps":
                return self._send(json.dumps({"models": [{"name": "qwen4:latest", "model": "qwen4:latest", "context_length": 65536}]}).encode())
            model.violations.append(f"unexpected GET {self.path}")
            return self._send(b"{}", status=404)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/api/show":
                return self._forward("POST", raw)
            body = json.loads(raw or b"{}")
            if self.path in ("/api/embed", "/v1/embeddings"):
                texts = body.get("input") or []
                texts = [texts] if isinstance(texts, str) else texts
                vectors = [[(int(hashlib.sha256(f"{t}{i}".encode()).hexdigest()[:8], 16) / 2**32) - 0.5 for i in range(768)] for t in texts]
                model.record({"t": time.time(), "role": "embedding", "inputs": len(texts)})
                if self.path == "/api/embed":
                    return self._send(json.dumps({"model": body.get("model"), "embeddings": vectors, "prompt_eval_count": 8}).encode())
                return self._send(json.dumps({"data": [{"embedding": v, "index": i} for i, v in enumerate(vectors)]}).encode())
            if self.path != "/api/chat":
                model.violations.append(f"unexpected POST {self.path}")
                return self._send(b"{}", status=404)
            message = model.answer(body)
            done = {"model": body.get("model"), "created_at": "2026-12-14T00:00:00Z", "done": True,
                    "done_reason": "stop", "prompt_eval_count": len(raw) // 4, "eval_count": max(5, len(message.get("content") or "") // 4),
                    "prompt_eval_duration": 1_000_000, "load_duration": 1_000_000}
            if body.get("stream"):
                lines = [{"model": body.get("model"), "created_at": "2026-12-14T00:00:00Z", "message": message, "done": False},
                         {**done, "message": {"role": "assistant", "content": ""}}]
                return self._send("".join(json.dumps(line) + "\n" for line in lines).encode(), "application/x-ndjson")
            return self._send(json.dumps({**done, "message": message}).encode())

    class Server(ThreadingHTTPServer):
        daemon_threads = True

    httpd = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--task", choices=sorted(TASKS), default="known-cause")
    parser.add_argument("--source", default=None)
    parser.add_argument("--start", default=None)
    parser.add_argument("--kriya", default=str(ROOT / ".venv" / "bin" / "kriya"))
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--pipeline", action="store_true", help="symptom task only: developer_mode pipeline (the kit's symptom-pipeline.yaml)")
    parser.add_argument("--developer-replay", default=None, help="sealed Developer answers to replay (tests/fixtures/adaptive_m1/*.json)")
    args = parser.parse_args()
    task = TASKS[args.task]
    if args.pipeline:
        assert args.task == "symptom", "--pipeline is the symptom task's comparison run"
        task = {**task, "config": str(KIT / "config" / "symptom-pipeline.yaml"), "conversations": 0}
    source, start = args.source or task["source"], args.start or task["start"]
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    source_before = (_git(source, "rev-parse", "HEAD"), _git(source, "status", "--porcelain")) if source else None

    project = out / "project"
    if source:
        subprocess.run(["git", "clone", "-q", "--no-hardlinks", source, str(project)], check=True)
        _git(project, "checkout", "-q", "-B", "main", start)
        _git(project, "remote", "remove", "origin")   # as the live targets: no origin
    else:
        project.mkdir()                                # greenfield: an empty folder; Kriya initialises git itself
    broken = (project / XML).read_text(encoding="utf-8") if args.task == "known-cause" else ""
    before_files = {p: (project / p).read_bytes() for p in (_git(project, "ls-files").splitlines() if source else [])}
    live_yaml = Path(task["config"] or (Path(source) / "kriya.yaml")).read_text(encoding="utf-8")

    replay = json.loads(Path(args.developer_replay).read_text(encoding="utf-8"))["turns"] if args.developer_replay else None
    model = Model(out, broken, replay, args.task, pipeline=args.pipeline)
    httpd = serve(model)
    url = f"http://127.0.0.1:{httpd.server_port}"
    yaml_text = live_yaml.replace("http://localhost:11434/v1", f"{url}/v1").replace("http://localhost:11434", url)
    if "developer_mode: adaptive" not in yaml_text and not args.pipeline:
        yaml_text = yaml_text.replace("\nautonomy:\n", "\nautonomy:\n  developer_mode: adaptive\n  developer_adaptive_max_turns: 16\n", 1)
    assert ("developer_mode: adaptive" in yaml_text) != args.pipeline and "localhost:11434" not in yaml_text
    (project / "kriya.yaml").write_text(yaml_text, encoding="utf-8")      # untracked, as the desktop's Project Setup leaves it
    shutil.copy(task["goal"], out / "goal.md")

    env = {**os.environ, "KRIYA_AUTHORITY_HOME": str(out / "authority")}
    env.pop("PYTHONPATH", None)
    # The approval a desktop launch checks is of the FOLDER's resolution (the launch passes no --config): approve exactly that.
    approve = subprocess.run([args.kriya, "authority", "approve", "--confirm"], cwd=project, env=env, capture_output=True, text=True)
    (out / "authority-approve.log").write_text(approve.stdout + approve.stderr, encoding="utf-8")
    sys.path.insert(0, str(ROOT / "tests"))
    from _review_channel_host import ScriptedHost

    launch_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]   # the shape the host gives (LAUNCH_ID_INVALID otherwise)
    waiter, host_sock = socket.socketpair()
    host = ScriptedHost(host_sock, str(project))
    reviews = []
    started = time.time()
    with open(out / "generate.log", "w", encoding="utf-8") as log:
        waiter_fd = waiter.fileno()
        generate = subprocess.Popen([args.kriya, "generate", "--launch-id", launch_id, "--json"], cwd=project, env=env,
                                    stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, pass_fds=(3,),
                                    preexec_fn=lambda: os.dup2(waiter_fd, 3))   # the host's socket at the waiter's CHANNEL_FD, as Electron does
        waiter.close()
        generate.stdin.write((out / "goal.md").read_bytes())
        generate.stdin.close()
        while generate.poll() is None and time.time() - started < args.timeout:
            try:
                frame = host.next_frame(timeout=5)
            except socket.timeout:
                continue
            except EOFError:
                break
            if frame.get("type") != "review":
                continue
            host.review_frame = frame
            result = host.decide("approve")
            reviews.append({"kind": frame["kind"], "review_id": frame["review_id"], "accepted": result.get("accepted"), "code": result.get("code")})
            print(f"review {frame['kind']} -> approve: {result.get('code')}", flush=True)
        generate.wait(timeout=max(1, args.timeout - (time.time() - started)))
    host.close()
    elapsed = round(time.time() - started, 1)
    httpd.shutdown()

    after = (project / XML).read_text(encoding="utf-8") if args.task == "known-cause" else ""
    applied_sha = hashlib.sha256((project / XML).read_bytes()).hexdigest() if args.task == "known-cause" else ""
    # Kriya applies to the working tree; it never commits (owner ruling). Greenfield: everything it created is untracked.
    changed = sorted(set(_git(project, "diff", "--name-only", "HEAD").splitlines())
                     | {p for p in _git(project, "ls-files", "--others", "--exclude-standard").splitlines()
                        if not p.startswith(("target/", "ignite-work/", ".kriya/")) and p != "kriya.yaml"})
    log_text = (out / "generate.log").read_text(encoding="utf-8", errors="replace")
    try:
        result = json.loads(log_text[log_text.rindex("\n{\n") + 1:])   # the launch's final JSON document (log lines precede it)
    except ValueError:
        result = {}
    evidence = Path.home() / ".kriya" / "state" / "attempt-evidence" / launch_id / "records.jsonl"
    records = [json.loads(line) for line in evidence.read_text(encoding="utf-8").splitlines()] if evidence.exists() else []
    staged = [r["payload"].get("after_digest") for r in records if r["kind"] == "candidate.change"]
    staged_by_path = {}
    for r in records:
        if r["kind"] == "candidate.change" and r["payload"].get("after_digest"):
            staged_by_path[r["payload"].get("path")] = r["payload"]["after_digest"]
    applied_by_path = {p: hashlib.sha256((project / p).read_bytes()).hexdigest() for p in changed if (project / p).is_file()}
    events = [r["payload"].get("kind") for r in records if r["kind"] == "mirror.event"]
    closed = next((r["payload"] for r in records if r["kind"] == "run.closed"), {})
    summary = {
        "generate_exit": generate.returncode, "approve_exit": approve.returncode, "launch_id": launch_id, "reviews": reviews,
        "elapsed_seconds": elapsed, "status": result.get("status"), "requirement_truth": (result.get("requirement_truth") or {}).get("status"),
        "terminal_status": closed.get("terminal_status"), "evidence": str(evidence),
        "workspace_changes": changed, "xml_is_the_fix": bool(broken) and after == broken.replace(igfs_block(broken), ""),
        "identity": {"staged_after_digest": staged, "applied_sha256": applied_sha, "same": staged == [applied_sha]},
        "adaptive_event": "developer.adaptive_conversation" in events, "bound_event": "candidate.self_correction_bound" in events,
        "roles": model.roles, "adaptive_conversations": model.conversations, "violations": model.violations,
        "developer_replay": args.developer_replay, "developer_requests": model.developer_requests,
        "source_unchanged": source_before is None or source_before == (_git(source, "rev-parse", "HEAD"), _git(source, "status", "--porcelain")),
        "task": args.task, "offered_tools": model.offered[:1] + model.offered[-1:], "pipeline": args.pipeline,
        "pipeline_developer_requests": model.pipeline_requests,
    }
    if args.task != "known-cause":
        return _task_verdict(args.task, task, summary, out, project, changed, before_files, staged_by_path, applied_by_path, model,
                             generate.returncode, result, closed, reviews)
    summary["verdict"] = "PASS" if (generate.returncode == 0 and result.get("status") == "success" and closed.get("terminal_status") == "SUCCESS"
                                    and changed == [XML] and summary["xml_is_the_fix"] and summary["identity"]["same"]
                                    and summary["adaptive_event"] and summary["bound_event"] and model.conversations == 1
                                    and not model.violations and summary["source_unchanged"]
                                    and (replay is None or model.developer_requests == len(replay))
                                    and [r["kind"] for r in reviews][-1:] == ["change_approval"]) else "FAIL"
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0 if summary["verdict"] == "PASS" else 1


def _task_verdict(name, task, summary, out, project, changed, before_files, staged_by_path, applied_by_path, model, exit_code, result,
                  closed, reviews) -> int:
    """Checkpoint C tasks: the expected files with the expected bytes, identity staged == applied per file, the expected number of adaptive
    conversations, no violation, and the kit's independent oracle PASS on the applied project."""
    if name == "symptom":
        expected = {PROTOCOL: before_files[PROTOCOL].decode("utf-8").replace(DEFECT, FIXED)}
    else:
        expected = {str(p.relative_to(GF / "files")): p.read_text(encoding="utf-8") for p in (GF / "files").rglob("*") if p.is_file()}
    content_ok = sorted(changed) == sorted(expected) and all((project / p).read_text(encoding="utf-8") == expected[p] for p in expected)
    identity_ok = bool(applied_by_path) and all(staged_by_path.get(p) == sha for p, sha in applied_by_path.items())
    oracle = subprocess.run(["bash", str(task["oracle"]), str(project)], capture_output=True, text=True, timeout=1800)
    (out / "oracle.log").write_text(oracle.stdout + oracle.stderr, encoding="utf-8")
    summary.update({"expected_files": sorted(expected), "content_ok": content_ok,
                    "identity": {"staged": staged_by_path, "applied": applied_by_path, "same": identity_ok},
                    "oracle_exit": oracle.returncode, "oracle_tail": oracle.stdout.strip().splitlines()[-3:]})
    summary["verdict"] = "PASS" if (exit_code == 0 and result.get("status") == "success" and closed.get("terminal_status") == "SUCCESS"
                                    and content_ok and identity_ok
                                    and (model.pipeline or (summary["adaptive_event"] and summary["bound_event"]))
                                    and (not model.pipeline or (model.pipeline_requests > 0 and not summary["adaptive_event"]))
                                    and model.conversations == task["conversations"] and not model.violations
                                    and summary["source_unchanged"] and oracle.returncode == 0
                                    and [r["kind"] for r in reviews][-1:] == ["change_approval"]) else "FAIL"
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0 if summary["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())

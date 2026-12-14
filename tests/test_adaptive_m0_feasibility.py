"""M0 adaptive Developer feasibility: the existing governed tool loop driven over the real Ollama native wire.

Deterministic reproducer of the cycle the M0 GO names - inspect source -> edit candidate -> execute the build check -> observe the
failure -> correct source -> obtain a passing check - on the Ignite project's starting bytes (``~/delete/10/test`` at 198b372, copied
into ``tests/fixtures/adaptive_m0``). The model is a loopback fake of Ollama's ``/api/chat`` answering in the shapes qwen4 produced
live in run 20261214T092035-3d3244e0 (parallel calls, arguments as objects, empty content); everything else is real: ``LLMClient``
with the ``ollama_native`` adapter, ``run_self_correction_loop`` and its dispatcher, ``AuthorizedFileWriter`` and the raw revisions.
The build check is a stand-in that reads the file's actual bytes (the real Maven + Spring XML check is exercised by the owner's
contained probe, ``scripts/adaptive_m0_probe.py``).
"""

import asyncio
import hashlib
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from kriya.config import AppConfig
from kriya.core.llm import LLMClient
from kriya.repository.snapshot import file_raw_digest
from kriya.workflow.self_correction import run_self_correction_loop

FIXTURES = Path(__file__).parent / "fixtures" / "adaptive_m0"
XML = "src/main/resources/ignite-config.xml"
BROKEN_BLOCK = (
    '        <property name="gridFileSystemConfiguration">\n'
    '            <bean class="org.apache.ignite.configuration.FileSystemConfiguration">\n'
    '                <property name="workDirectory" value="#{systemProperties[\'java.io.tmpdir\']}/ignite-work"/>\n'
    '            </bean>\n'
    '        </property>\n'
)
SPRING_XML_FAILURE = (
    "Maven compilation succeeded, but a Spring XML file of this change names classes or properties this build does not have "
    "(SPRING_XML_UNRESOLVED), so the application context cannot load:\n"
    f"- {XML} line 13: bean class 'org.apache.ignite.configuration.FileSystemConfiguration' is not in this build"
)


class _Loopback(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


class _ScriptedOllama:
    """Answers each /api/chat request with the next scripted assistant message; records every request body."""

    def __init__(self, turns, before_turn=None):
        self.turns = list(turns)
        self.before_turn = before_turn or {}
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 5

            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                body = json.loads(raw)
                server.requests.append((self.path, body))
                hook = server.before_turn.get(len(server.requests))
                if hook is not None:
                    hook()
                message = server.turns.pop(0) if server.turns else {"role": "assistant", "content": "out of script"}
                calls = message.get("tool_calls")
                payload = json.dumps({"model": "qwen4:latest", "message": message, "done": True,
                                      "done_reason": "tool_calls" if calls else "stop",
                                      "prompt_eval_count": len(raw) // 4, "eval_count": 5}).encode()  # a realistic count
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = _Loopback(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def tool_results(self, request_number):
        """The tool messages request ``request_number`` (1-based) carried back to the model."""
        return [m["content"] for m in self.requests[request_number - 1][1]["messages"] if m["role"] == "tool"]


def _calls(*calls):
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": f"call_{i}", "function": {"name": name, "arguments": args}} for i, (name, args) in enumerate(calls)]}


def _say(text):
    return {"role": "assistant", "content": text}


def _patch(search, replace=""):
    return ("apply_patch", {"filepath": XML, "edits": [{"search": search, "replace": replace}]})


@pytest.fixture
def project(tmp_path):
    """The Ignite project's starting bytes in a git worktree (a candidate worktree is a git checkout of the start commit)."""
    root = tmp_path / "candidate"
    (root / "src/main/resources").mkdir(parents=True)
    (root / XML).write_bytes((FIXTURES / "ignite-config.xml").read_bytes())
    (root / "pom.xml").write_bytes((FIXTURES / "pom.xml").read_bytes())
    for argv in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "start"]):
        subprocess.run(["git", *argv], cwd=root, check=True)
    return root


def _build_check(root, calls):
    """Stand-in compile + Spring XML check over the files' ACTUAL bytes (never the model's claim)."""
    def run_compile_check(files, **_):
        calls.append(sorted(files))
        if "FileSystemConfiguration" in (root / XML).read_text(encoding="utf-8"):
            return {"success": False, "output": SPRING_XML_FAILURE}
        return {"success": True, "output": "BUILD SUCCESS"}
    return SimpleNamespace(tree_binding=None, dependency_lookup_allowed=False, run_compile_check=run_compile_check,
                           inspect_external_class=lambda fqcn: None)


def _native_config(url):
    config = AppConfig()
    config.llm.base_url = url
    config.llm.model = "qwen4:latest"
    config.llm.inference_runtime = "ollama_native"
    config.llm.context_window = 65536
    config.llm.capabilities.native_tool_calls = True
    config.llm_chain = []
    return config


def _run(root, turns, *, writable=(XML,), before_turn=None, max_turns=10):
    server = _ScriptedOllama(turns, before_turn)
    checks = []

    async def go():
        llm = LLMClient(_native_config(server.url))
        try:
            return await run_self_correction_loop(
                llm=llm, worktree_path=str(root), validator=_build_check(root, checks),
                files_in_scope=[XML, "pom.xml"], writable_files=list(writable),
                compile_error_output="The application fails at startup. Find the cause and fix it; check your fix with recompile.",
                active_code_context="", max_turns=max_turns)
        finally:
            await llm.aclose()

    try:
        return asyncio.run(go()), server, checks
    finally:
        server.close()


FIXED_BYTES = (FIXTURES / "ignite-config.xml").read_bytes().replace(BROKEN_BLOCK.encode(), b"")


def test_the_loop_observes_the_real_failure_corrects_its_own_mistakes_and_reaches_a_passing_check(project):
    turns = [
        _calls(("recompile", {})),                                                        # 1 observe: run the check first
        _calls(("read_file", {"filepath": XML}), ("list_dependencies", {})),              # 2 inspect (parallel, as qwen4 does)
        _calls(("inspect_class", {"fully_qualified_name": "org.apache.ignite.configuration.FileSystemConfiguration"})),
        _calls(("run_shell", {"command": "mvn package"})),                                # 4 a tool that does not exist
        _calls(_patch("<property name=\"jobWorkDirectory\" value=\"x\"/>")),             # 5 a patch whose anchor is not in the file
        _calls(_patch(BROKEN_BLOCK.rstrip("\n"))),                                        # 6 the correction
        _calls(("recompile", {})),                                                        # 7 the check passes
    ]
    result, server, checks = _run(project, turns)

    assert result.resolved, result
    assert result.turns_used == 7
    # Every result went back into the SAME conversation, in order: the failure, the refusals, then the success.
    assert any(r.startswith("FAILURE:") and "FileSystemConfiguration" in r for r in server.tool_results(2))
    assert any(r.startswith("ERROR: unknown tool 'run_shell'") for r in server.tool_results(5))
    assert any(r.startswith("ERROR: patch did not apply") for r in server.tool_results(6))
    assert any(r.startswith("Patch applied") for r in server.tool_results(7))
    assert result.final_compile_output.startswith("SUCCESS")
    assert len(server.requests) == 7 and all(path == "/api/chat" for path, _ in server.requests)
    # Native protocol: tools offered on every turn; an earlier call travels back with its arguments as an object.
    assert all(body["tools"] for _, body in server.requests)
    sent_back = [c for m in server.requests[-1][1]["messages"] if m["role"] == "assistant" for c in m.get("tool_calls", [])]
    assert {"function": {"name": "list_dependencies", "arguments": {}}} in sent_back
    # Candidate identity: the written bytes are exactly the correction, and the loop's revision is the file's raw digest.
    assert (project / XML).read_bytes() == FIXED_BYTES
    assert result.written_revisions == {XML: file_raw_digest(str(project / XML))}
    assert file_raw_digest(str(project / XML)) == hashlib.sha256(FIXED_BYTES).hexdigest()
    assert (project / "pom.xml").read_bytes() == (FIXTURES / "pom.xml").read_bytes()
    # The build check really ran on the actual bytes, twice (observed failure, then success), over the unit's files.
    assert checks == [sorted([XML, "pom.xml"])] * 2


def test_a_model_declaration_of_success_never_ends_the_loop_as_resolved(project):
    turns = [_calls(("recompile", {})), _calls(_patch(BROKEN_BLOCK.rstrip("\n"))), _say("Fixed. The build passes now.")]
    result, _server, checks = _run(project, turns)

    assert not result.resolved
    assert result.final_compile_output.startswith("FAILURE")  # the last REAL check result, not the model's words
    assert len(checks) == 1
    # The write it made stays a governed candidate write with its revision; the caller's own gates must judge it.
    assert result.written_revisions == {XML: file_raw_digest(str(project / XML))}


def test_a_write_outside_the_writable_scope_is_refused_and_ends_the_loop(project):
    pom_before = (project / "pom.xml").read_bytes()
    turns = [_calls(("apply_patch", {"filepath": "pom.xml", "edits": [{"search": "<modelVersion>4.0.0</modelVersion>",
                                                                         "replace": "<modelVersion>4.0.1</modelVersion>"}]}))]
    result, _server, _checks = _run(project, turns)

    assert not result.resolved
    assert result.scope_conflict_files == ["pom.xml"]
    assert (project / "pom.xml").read_bytes() == pom_before
    assert result.written_revisions == {}


def test_a_file_changed_behind_the_loop_is_never_overwritten(project):
    def someone_else_edits():
        path = project / XML
        path.write_bytes(path.read_bytes() + b"<!-- edited elsewhere -->\n")

    turns = [_calls(("read_file", {"filepath": XML})), _calls(_patch(BROKEN_BLOCK.rstrip("\n"))), _say("stop")]
    result, server, _checks = _run(project, turns, before_turn={2: someone_else_edits})

    assert not result.resolved
    assert any(r.startswith("ERROR:") and "Re-read" in r for r in server.tool_results(3))
    assert (project / XML).read_bytes().endswith(b"<!-- edited elsewhere -->\n")
    assert BROKEN_BLOCK.encode() in (project / XML).read_bytes()
    assert result.written_revisions == {}


def test_the_fixture_is_the_starting_commits_bytes():
    """Guards the reproducer's premise: the fixture holds the broken block exactly once."""
    assert (FIXTURES / "ignite-config.xml").read_bytes().count(BROKEN_BLOCK.encode()) == 1
    assert os.path.getsize(FIXTURES / "pom.xml") > 0

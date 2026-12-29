#!/usr/bin/env python3
"""Offline security, protocol, and regression tests for Cellmate."""

from __future__ import annotations

import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server  # noqa: E402

RESERVED = ("cage", "guest", "vm", "virtual machine", "虚拟机", "客机")
REQUIRED_LOCALES = (
    "zh-CN",
    "zh-TW",
    "ru",
    "ar",
    "fa",
    "ko",
    "es",
    "my",
    "be",
    "ps",
    "prs",
    "am",
    "so",
    "ti",
    "fr",
)


def assert_no_reserved(where: str, text: str) -> None:
    lowered = text.lower()
    words = set(re.split(r"[^a-z0-9\u0080-\U0010ffff]+", lowered))
    for word in RESERVED:
        hit = (word in lowered) if (" " in word or not word.isascii()) else (word in words)
        if hit:
            raise AssertionError(f"{where} contains reserved word {word!r}: {text!r}")


def _make_handler(models_body: bytes, redirect_to: str | None = None, seen_headers: list[dict[str, str]] | None = None):
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if seen_headers is not None:
                seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            if redirect_to:
                self.send_response(302)
                self.send_header("Location", redirect_to)
                self.end_headers()
                return
            if self.path.startswith("/v1/models") or self.path.startswith("/models"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(models_body)))
                self.end_headers()
                self.wfile.write(models_body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    return _Handler


def _start_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, int]:
    httpd = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def _stop_server(httpd: HTTPServer) -> None:
    httpd.shutdown()
    httpd.server_close()


class CellmateTests(unittest.TestCase):
    def test_manifest_source_i18n_and_tools_compliance(self) -> None:
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "cellmate")
        self.assertEqual(manifest["version"], server.VERSION)
        self.assertEqual(manifest["kind"], "guest")
        self.assertEqual(manifest["permissions"], ["files", "commands", "network"])
        settings_by_id = {s["id"]: s for s in manifest["contributes"]["settings"]}
        self.assertNotIn("default", settings_by_id["default-model"])
        self.assertIn("local-gateway", settings_by_id["protocol"]["choices"])

        shown = [manifest["name"], manifest["displayName"], manifest["description"]]
        for st in manifest["contributes"]["settings"]:
            shown.extend([st["title"], st["description"]])
        assert_no_reserved("plugin.json", json.dumps(shown, ensure_ascii=False))

        source = json.loads((ROOT / "source.json").read_text(encoding="utf-8"))
        self.assertEqual(source["license"], "MIT")
        self.assertTrue((ROOT / "LICENSE").is_file())

        i18n = json.loads((ROOT / "i18n.json").read_text(encoding="utf-8"))
        self.assertEqual(set(REQUIRED_LOCALES) - set(i18n), set())
        for locale, entry in i18n.items():
            self.assertLessEqual(len(entry["displayName"]), 80)
            self.assertLessEqual(len(entry["description"]), 600)
            assert_no_reserved(f"i18n[{locale}]", json.dumps(entry, ensure_ascii=False))

        assert_no_reserved("server.TOOLS", json.dumps(server.TOOLS, ensure_ascii=False))

    def test_url_protocol_model_and_redaction(self) -> None:
        url, err = server._normalize_base_url("anthropic-messages", "https://api.anthropic.com/v1/")
        self.assertIsNone(err)
        self.assertEqual(url, "https://api.anthropic.com")
        self.assertEqual(server._infer_direct_protocol("https://proxy.example.com/anthropic-style/v1"), "openai-completions")
        self.assertEqual(server._infer_direct_protocol("https://api.anthropic.com"), "anthropic-messages")
        self.assertEqual(server._infer_direct_protocol("https://generativelanguage.googleapis.com/v1beta"), "google-generative-ai")
        self.assertEqual(server._infer_direct_protocol("https://api.openai.com/v1"), "openai-responses")

        for bad in (
            "https://user:pass@api.openai.com/v1",
            "https://api.openai.com/v1;session=abc",
            "https://api.openai.com/v1;foo=bar/models",
            "https://api.openai.com/v1?key=sk-secret123456",
            "https://api.openai.com/v1#frag",
            "ftp://api.openai.com/v1",
            "https://api.openai.com:notaport/v1",
        ):
            _, bad_err = server._normalize_base_url("openai-completions", bad)
            self.assertIsNotNone(bad_err, f"expected error for {bad}")

        self.assertEqual(server._redact_url("https://user:pass@example.com:8443/v1?key=abc#x"), "https://example.com:8443/v1")

        secret = "sk-proj-supersecretvalue12345"
        redacted = server._redact_secrets(f"Authorization: Bearer {secret} err={secret}", (secret,))
        self.assertNotIn(secret, redacted)
        proxy_red = server._redact_secrets("proxy http://alice:hunter2@proxy.local:8080 failed")
        self.assertNotIn("hunter2", proxy_red)
        json_red = server._redact_secrets('{"x-api-key": "mysecret987654", "authorization": "Bearer tok987654321"}')
        self.assertNotIn("mysecret987654", json_red)
        self.assertNotIn("tok987654321", json_red)

        # OpenRouter provider/model prefix must NOT be stripped.
        mid, merr = server._validate_model_id("openai/gpt-4o", "")
        self.assertIsNone(merr)
        self.assertEqual(mid, "openai/gpt-4o")
        # Blank default model produces a clear error instead of guessing a model.
        blank, berr = server._validate_model_id(None, "")
        self.assertIsNone(blank)
        self.assertIn("no model specified", berr or "")
        # Invalid traversal model rejected.
        bad_mid, bad_merr = server._validate_model_id("../etc/passwd", "")
        self.assertIsNone(bad_mid)
        self.assertIsNotNone(bad_merr)

    def test_cross_origin_redirect_blocked_and_size_capped(self) -> None:
        target_headers: list[dict[str, str]] = []
        target_srv, target_port = _start_server(
            _make_handler(json.dumps({"data": [{"id": "leaked"}]}).encode(), seen_headers=target_headers)
        )
        src_srv, src_port = _start_server(
            _make_handler(b"", redirect_to=f"http://127.0.0.1:{target_port}/v1/models")
        )
        big_srv, big_port = _start_server(_make_handler(b"x" * (server.MAX_MODELS_RESPONSE_BYTES + 128)))
        try:
            cfg = server.RuntimeConfig("direct", "openai-completions", f"http://127.0.0.1:{src_port}/v1", "sk-topsecret-123456", "", [])
            models, err = server._fetch_direct_models(cfg)
            self.assertEqual(models, [])
            self.assertIn("Cross-origin redirect", err or "")
            self.assertEqual(target_headers, [])

            big_cfg = server.RuntimeConfig("direct", "openai-completions", f"http://127.0.0.1:{big_port}/v1", "", "", [])
            models, err = server._fetch_direct_models(big_cfg)
            self.assertEqual(models, [])
            self.assertIn("exceeded", err or "")
        finally:
            _stop_server(src_srv)
            _stop_server(target_srv)
            _stop_server(big_srv)

    def test_tool_allowlist_workdir_and_permission_mode_validation(self) -> None:
        old = os.environ.copy()
        try:
            for k in list(os.environ):
                if k.startswith("CELLMATE_"):
                    os.environ.pop(k, None)
            os.environ["CELLMATE_PROTOCOL"] = "openai-completions"
            os.environ["CELLMATE_BASE_URL"] = "http://127.0.0.1:9/v1"
            os.environ["CELLMATE_DEFAULT_MODEL"] = "test-model"

            for bad_args in (
                {"prompt": "hi", "tools": None},
                {"prompt": "hi", "tools": "read,unknown_tool"},
                {"prompt": "hi", "tools": "--exec"},
                {"prompt": "hi", "tools": ["read"]},
                {"prompt": "hi", "permission_mode": "bypassPermissions"},
                {"prompt": "hi", "permission_mode": None},
                {"prompt": "hi", "workdir": "/nonexistent/cellmate-missing-dir-12345"},
                {"prompt": "hi", "backend": 123},
                {"prompt": "hi", "effort": ["low"]},
                {"prompt": "hi", "wait_sec": True},
                {"prompt": "hi", "timeout_sec": 5},
                {"prompt": "hi", "backend": "claude", "tools": "", "allowed_tools": "Read"},
            ):
                res = server._handle_ask(bad_args)
                self.assertTrue(res["isError"], f"expected error for {bad_args}, got {res}")

            # Directory with +x must not be mistaken for executable binary.
            with tempfile.TemporaryDirectory() as tmp:
                self.assertFalse(server._is_executable_file(tmp))
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_jsonrpc_error_handling_and_notifications(self) -> None:
        env = server._build_minimal_env()
        proc = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        assert proc.stdin and proc.stdout and proc.stderr
        try:
            lines = [
                # Notifications without id must emit NO response.
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "method": "unknown/notify", "params": "bad"}),
                # Malformed request shapes must emit responses and never hang.
                json.dumps([1, 2, 3]),
                json.dumps({"jsonrpc": "2.0", "id": True, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": [1], "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": "bad"}),
                json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "cellmate_ask", "arguments": "bad"}}),
                json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "cellmate_health", "arguments": {}}}),
            ]
            proc.stdin.write("\n".join(lines) + "\n")
            proc.stdin.flush()

            got = [json.loads(proc.stdout.readline()) for _ in range(6)]
            ids = [g["id"] for g in got]
            self.assertEqual(ids.count(None), 3)
            self.assertIn(10, ids)
            self.assertIn(11, ids)
            self.assertIn(12, ids)
            by_id = {g["id"]: g for g in got if g["id"] is not None}
            self.assertEqual(by_id[10]["error"]["code"], -32602)
            self.assertTrue(by_id[11]["result"]["isError"])
            self.assertEqual(by_id[12]["result"]["structuredContent"]["version"], server.VERSION)
            self.assertIn(by_id[12]["result"]["structuredContent"]["mode"], ("unconfigured", "local_gateway"))
        finally:
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
            proc.wait(timeout=5)

    @unittest.skipIf(os.name == "nt", "POSIX executable mock CLI tests run on Linux")
    def test_posix_env_isolation_redaction_claude_stdin_and_malformed_jsonl(self) -> None:
        secret = "sk-proj-mocksecretvalue987654"
        host_anth = "sk-ant-host-leak-should-never-pass"
        with tempfile.TemporaryDirectory() as tmp:
            fake_pi = pathlib.Path(tmp) / "mock_pi"
            fake_pi.write_text(
                (
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys\n"
                    "assert 'CELLMATE_API_KEY' not in os.environ\n"
                    "assert 'OPENAI_API_KEY' not in os.environ\n"
                    "assert 'ANTHROPIC_API_KEY' not in os.environ\n"
                    "assert 'ANTHROPIC_AUTH_TOKEN' not in os.environ\n"
                    f"assert os.environ.get('CELLMATE_RUNTIME_KEY') == {secret!r}\n"
                    "assert '--' in sys.argv\n"
                    "agent_dir = os.environ['PI_CODING_AGENT_DIR']\n"
                    "models = json.loads(open(os.path.join(agent_dir, 'models.json')).read())\n"
                    "assert models['providers']['cellmate']['models'][0]['id'] == 'openai/gpt-4o'\n"
                    "print(json.dumps({'type': 'message_end', 'message': 'not-a-dict'}))\n"
                    "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'usage': {'input': 'bad'}, 'content': 'bad'}}))\n"
                    "print(json.dumps({'type': 'turn_start'}))\n"
                    f"sys.stderr.write('upstream leak: Bearer {secret}\\n')\n"
                    "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop', "
                    "'usage': {'input': 7, 'output': 3, 'cacheRead': 0, 'cacheWrite': 0, 'totalTokens': 10}, "
                    f"'content': [{{'type': 'text', 'text': 'OK echo {secret}'}}]}}}}))\n"
                    "print(json.dumps({'type': 'agent_end'}))\n"
                ),
                encoding="utf-8",
            )
            fake_claude = pathlib.Path(tmp) / "mock_claude"
            fake_claude.write_text(
                (
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys\n"
                    "assert 'CELLMATE_API_KEY' not in os.environ\n"
                    "assert os.environ.get('ANTHROPIC_API_KEY') == 'cellmate-no-auth'\n"
                    "assert 'ANTHROPIC_AUTH_TOKEN' not in os.environ\n"
                    "assert os.environ.get('CLAUDE_CONFIG_DIR') and os.path.isdir(os.environ['CLAUDE_CONFIG_DIR'])\n"
                    "assert os.environ.get('XDG_CONFIG_HOME') == os.environ['CLAUDE_CONFIG_DIR']\n"
                    "assert '--setting-sources' in sys.argv and sys.argv[sys.argv.index('--setting-sources') + 1] == ''\n"
                    "assert '--allowedTools' not in sys.argv\n"
                    "prompt = sys.stdin.read()\n"
                    "assert prompt == '-leading-dash-prompt', repr(prompt)\n"
                    "assert '-leading-dash-prompt' not in sys.argv\n"
                    "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'CLAUDE_STDIN_OK'}]}}))\n"
                    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'CLAUDE_STDIN_OK'}))\n"
                ),
                encoding="utf-8",
            )
            os.chmod(fake_pi, 0o755)
            os.chmod(fake_claude, 0o755)

            env = os.environ.copy()
            env["CELLMATE_PROTOCOL"] = "openai-completions"
            env["CELLMATE_BASE_URL"] = "http://127.0.0.1:9/v1"
            env["CELLMATE_API_KEY"] = secret
            env["OPENAI_API_KEY"] = "sk-host-openai-must-strip"
            env["ANTHROPIC_API_KEY"] = host_anth
            env["ANTHROPIC_AUTH_TOKEN"] = "anth-tok-must-strip"
            env["CELLMATE_PI_BIN"] = str(fake_pi)
            env["CELLMATE_CLAUDE_BIN"] = str(fake_claude)

            proc = subprocess.Popen(
                [sys.executable, "-u", str(ROOT / "server.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            assert proc.stdin and proc.stdout and proc.stderr
            try:
                proc.stdin.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {
                                "name": "cellmate_ask",
                                "arguments": {"prompt": "-dash", "model": "openai/gpt-4o", "wait_sec": 10},
                            },
                        }
                    )
                    + "\n"
                )
                proc.stdin.flush()
                pi_res = json.loads(proc.stdout.readline())["result"]
                self.assertFalse(pi_res["isError"], pi_res)
                self.assertNotIn(secret, json.dumps(pi_res))
                log_path = pi_res["structuredContent"]["log_path"]
                self.assertIsNotNone(log_path)
                self.assertEqual(os.stat(log_path).st_mode & 0o777, 0o600)
                self.assertNotIn(secret, pathlib.Path(log_path).read_text(encoding="utf-8"))
            finally:
                proc.stdin.close()
                proc.stdout.close()
                proc.stderr.close()
                proc.wait(timeout=5)
            # Log file must be deleted on server shutdown.
            self.assertFalse(os.path.exists(log_path))

            # Claude direct mode with blank API key must NOT forward host ANTHROPIC_API_KEY.
            env2 = os.environ.copy()
            env2["CELLMATE_PROTOCOL"] = "anthropic-messages"
            env2["CELLMATE_BASE_URL"] = "http://127.0.0.1:9"
            env2["CELLMATE_API_KEY"] = ""
            env2["ANTHROPIC_API_KEY"] = host_anth
            env2["ANTHROPIC_AUTH_TOKEN"] = "anth-tok-must-strip"
            env2["CELLMATE_CLAUDE_BIN"] = str(fake_claude)
            proc2 = subprocess.Popen(
                [sys.executable, "-u", str(ROOT / "server.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env2,
            )
            assert proc2.stdin and proc2.stdout and proc2.stderr
            try:
                proc2.stdin.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "cellmate_ask",
                                "arguments": {
                                    "prompt": "-leading-dash-prompt",
                                    "backend": "claude",
                                    "model": "claude-sonnet-4-6",
                                    "tools": "",
                                    "wait_sec": 10,
                                },
                            },
                        }
                    )
                    + "\n"
                )
                proc2.stdin.flush()
                cl_res = json.loads(proc2.stdout.readline())["result"]
                self.assertFalse(cl_res["isError"], cl_res)
                self.assertEqual(cl_res["content"][0]["text"], "CLAUDE_STDIN_OK")
            finally:
                proc2.stdin.close()
                proc2.stdout.close()
                proc2.stderr.close()
                proc2.wait(timeout=5)

    @unittest.skipIf(os.name == "nt", "POSIX process group cleanup test runs on Linux")
    def test_posix_shutdown_kills_grandchild_and_cleans_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = pathlib.Path(tmp) / "grandchild.pid"
            dir_file = pathlib.Path(tmp) / "agent_dir.txt"
            fake_pi = pathlib.Path(tmp) / "spawn_grandchild"
            fake_pi.write_text(
                (
                    "#!/usr/bin/env python3\n"
                    "import os, subprocess, sys, time\n"
                    f"open({str(dir_file)!r}, 'w').write(os.environ['PI_CODING_AGENT_DIR'])\n"
                    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                    f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
                    "time.sleep(30)\n"
                ),
                encoding="utf-8",
            )
            os.chmod(fake_pi, 0o755)
            env = os.environ.copy()
            env["CELLMATE_PROTOCOL"] = "openai-completions"
            env["CELLMATE_BASE_URL"] = "http://127.0.0.1:9/v1"
            env["CELLMATE_PI_BIN"] = str(fake_pi)
            proc = subprocess.Popen(
                [sys.executable, "-u", str(ROOT / "server.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            assert proc.stdin and proc.stdout and proc.stderr
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "cellmate_ask", "arguments": {"prompt": "hi", "model": "m", "wait_sec": 0}},
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            res = json.loads(proc.stdout.readline())["result"]
            self.assertEqual(res["structuredContent"]["status"], "running")

            deadline = time.time() + 5.0
            while time.time() < deadline and not pid_file.exists():
                time.sleep(0.05)
            self.assertTrue(pid_file.exists())
            gc_pid = int(pid_file.read_text().strip())
            agent_dir = dir_file.read_text().strip()

            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
            proc.wait(timeout=8)
            time.sleep(0.2)

            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)
            self.assertFalse(os.path.exists(agent_dir))

    def test_claude_empty_key_non_loopback_and_bad_bin_fail_closed(self) -> None:
        old = os.environ.copy()
        try:
            for k in list(os.environ):
                if k.startswith("CELLMATE_"):
                    os.environ.pop(k, None)
            os.environ["CELLMATE_PROTOCOL"] = "anthropic-messages"
            os.environ["CELLMATE_DEFAULT_MODEL"] = "claude-sonnet-4-6"
            # Blank URL defaults to https://api.anthropic.com (non-loopback) with blank key -> must fail closed.
            res1 = server._handle_ask({"prompt": "hi", "backend": "claude"})
            self.assertTrue(res1["isError"])
            self.assertIn("non-loopback", res1["content"][0]["text"])

            os.environ["CELLMATE_BASE_URL"] = "https://proxy.example.com"
            res2 = server._handle_ask({"prompt": "hi", "backend": "claude"})
            self.assertTrue(res2["isError"])
            self.assertIn("non-loopback", res2["content"][0]["text"])

            # Explicit nonexistent binary env vars must fail closed (never silently fall back to PATH/npx).
            os.environ["CELLMATE_PROTOCOL"] = "openai-completions"
            os.environ["CELLMATE_BASE_URL"] = "http://127.0.0.1:9/v1"
            os.environ["CELLMATE_PI_BIN"] = "/nonexistent/cellmate-pi-missing"
            res3 = server._handle_ask({"prompt": "hi", "backend": "pi"})
            self.assertTrue(res3["isError"])
            self.assertIn("CELLMATE_PI_BIN", res3["content"][0]["text"])

            os.environ["CELLMATE_PROTOCOL"] = "anthropic-messages"
            os.environ["CELLMATE_BASE_URL"] = "http://127.0.0.1:9"
            os.environ["CELLMATE_CLAUDE_BIN"] = "/nonexistent/cellmate-claude-missing"
            res4 = server._handle_ask({"prompt": "hi", "backend": "claude"})
            self.assertTrue(res4["isError"])
            self.assertIn("CELLMATE_CLAUDE_BIN", res4["content"][0]["text"])
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_early_cancel_no_abba_deadlock_and_cleans_log(self) -> None:
        tmp_dir = tempfile.mkdtemp(prefix="cellmate-early-cancel-")
        job = server.CellmateJob(
            job_id="earlycancel1",
            cmd=[sys.executable, "-c", "pass"],
            env=server._build_minimal_env(),
            cwd=None,
            model="m",
            effort="medium",
            timeout_sec=10,
            temp_dir=tmp_dir,
            request_id=777,
        )
        job.cancel_requested = True
        with server.JOBS_LOCK:
            server.JOBS[job.job_id] = job
            server.REQUEST_TO_JOB[777] = job.job_id

        stop_hammer = threading.Event()
        errors: list[Exception] = []

        def _hammer() -> None:
            try:
                while not stop_hammer.is_set():
                    with server.JOBS_LOCK:
                        _ = [j.summary() for j in server.JOBS.values()]
            except Exception as exc:
                errors.append(exc)

        t_h = threading.Thread(target=_hammer, daemon=True)
        t_s = threading.Thread(target=job.start, daemon=True)
        t_h.start()
        t_s.start()
        t_s.join(timeout=3.0)
        stop_hammer.set()
        t_h.join(timeout=2.0)

        try:
            self.assertFalse(t_s.is_alive(), "Deadlock detected in early-cancel path")
            self.assertEqual(errors, [])
            self.assertEqual(job.status, "cancelled")
            self.assertIsNone(job.log_path)
            self.assertFalse(os.path.exists(tmp_dir))
            with server.JOBS_LOCK:
                self.assertNotIn(777, server.REQUEST_TO_JOB)
        finally:
            with server.JOBS_LOCK:
                server.JOBS.pop(job.job_id, None)
                server.REQUEST_TO_JOB.pop(777, None)
            server._remove_log_dir()

    def test_shutdown_flag_blocks_new_ask_atomically(self) -> None:
        old = os.environ.copy()
        old_shutting = server._SHUTTING_DOWN
        try:
            for k in list(os.environ):
                if k.startswith("CELLMATE_"):
                    os.environ.pop(k, None)
            os.environ["CELLMATE_PROTOCOL"] = "openai-completions"
            os.environ["CELLMATE_BASE_URL"] = "http://127.0.0.1:9/v1"
            os.environ["CELLMATE_DEFAULT_MODEL"] = "test-model"
            os.environ["CELLMATE_PI_BIN"] = sys.executable
            with server.JOBS_LOCK:
                server._SHUTTING_DOWN = True
            res = server._handle_ask({"prompt": "hi"})
            self.assertTrue(res["isError"])
            self.assertIn("shutting down", res["content"][0]["text"])
        finally:
            with server.JOBS_LOCK:
                server._SHUTTING_DOWN = old_shutting
            os.environ.clear()
            os.environ.update(old)

    def test_local_gateway_fail_closed_when_claude_wrapper_missing(self) -> None:
        old_resolve = server._resolve_runtime_config
        old_exec = server._is_executable_file
        try:
            server._resolve_runtime_config = lambda: (
                server.RuntimeConfig("local_gateway", "local-gateway", "http://127.0.0.1:3456/v1", "", "gpt-6.3-astra", []),
                None,
            )
            server._is_executable_file = lambda p: p == server._LOCAL_CCR_PI_BIN
            res = server._handle_ask({"prompt": "hi", "backend": "claude"})
            self.assertTrue(res["isError"])
            self.assertIn("local gateway claude wrapper is missing", res["content"][0]["text"])
        finally:
            server._resolve_runtime_config = old_resolve
            server._is_executable_file = old_exec

    @unittest.skipIf(os.name == "nt", "POSIX normal-exit grandchild cleanup test runs on Linux")
    def test_posix_normal_leader_exit_reaps_grandchild_inherited_and_closed_stdio(self) -> None:
        for mode in ("inherit", "closed"):
            with self.subTest(stdio=mode), tempfile.TemporaryDirectory() as tmp:
                pid_file = pathlib.Path(tmp) / "gc.pid"
                dir_file = pathlib.Path(tmp) / "agent_dir.txt"
                fake_pi = pathlib.Path(tmp) / f"mock_pi_{mode}"
                stdio_args = "" if mode == "inherit" else ", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
                fake_pi.write_text(
                    (
                        "#!/usr/bin/env python3\n"
                        "import json, os, subprocess, sys\n"
                        f"open({str(dir_file)!r}, 'w').write(os.environ['PI_CODING_AGENT_DIR'])\n"
                        f"gc = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)']{stdio_args})\n"
                        f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
                        "print(json.dumps({'type': 'turn_start'}), flush=True)\n"
                        "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop', "
                        "'usage': {'input': 5, 'output': 2, 'cacheRead': 0, 'cacheWrite': 0, 'totalTokens': 7}, "
                        "'content': [{'type': 'text', 'text': 'LEADER_DONE'}]}}), flush=True)\n"
                        "print(json.dumps({'type': 'agent_end'}), flush=True)\n"
                    ),
                    encoding="utf-8",
                )
                os.chmod(fake_pi, 0o755)
                old = os.environ.copy()
                try:
                    for k in list(os.environ):
                        if k.startswith("CELLMATE_"):
                            os.environ.pop(k, None)
                    os.environ["CELLMATE_PROTOCOL"] = "openai-completions"
                    os.environ["CELLMATE_BASE_URL"] = "http://127.0.0.1:9/v1"
                    os.environ["CELLMATE_PI_BIN"] = str(fake_pi)
                    t0 = time.monotonic()
                    res = server._handle_ask({"prompt": "hi", "model": "m", "wait_sec": 10})
                    elapsed = time.monotonic() - t0
                    self.assertFalse(res["isError"], res)
                    self.assertEqual(res["structuredContent"]["status"], "completed")
                    self.assertEqual(res["content"][0]["text"], "LEADER_DONE")
                    self.assertLess(elapsed, 4.0)
                    gc_pid = int(pid_file.read_text().strip())
                    agent_dir = dir_file.read_text().strip()
                    time.sleep(0.15)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(gc_pid, 0)
                    self.assertFalse(os.path.exists(agent_dir))
                finally:
                    os.environ.clear()
                    os.environ.update(old)
                    server._remove_log_dir()

    def test_prepare_pi_direct_dir_rolls_back_on_write_error(self) -> None:
        created: list[str] = []
        orig_mkdtemp = server.tempfile.mkdtemp
        orig_dump = server.json.dump

        def _track_mkdtemp(*args: object, **kwargs: object) -> str:
            path = orig_mkdtemp(*args, **kwargs)
            created.append(path)
            return path

        def _fail_dump(*args: object, **kwargs: object) -> None:
            raise OSError("disk full")

        try:
            server.tempfile.mkdtemp = _track_mkdtemp  # type: ignore[assignment]
            server.json.dump = _fail_dump  # type: ignore[assignment]
            cfg = server.RuntimeConfig("direct", "openai-completions", "http://127.0.0.1:9/v1", "", "m", [])
            with self.assertRaises(OSError):
                server._prepare_pi_direct_dir(cfg, "m", "medium")
            self.assertEqual(len(created), 1)
            self.assertFalse(os.path.exists(created[0]))
        finally:
            server.tempfile.mkdtemp = orig_mkdtemp
            server.json.dump = orig_dump

    @unittest.skipIf(os.name == "nt", "POSIX handoff SIGKILL test runs on Linux")
    def test_posix_reap_pgid_unconditional_sigkill_even_if_proc_scan_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = pathlib.Path(tmp) / "gc.pid"
            fake_pi = pathlib.Path(tmp) / "mock_handoff"
            fake_pi.write_text(
                (
                    "#!/usr/bin/env python3\n"
                    "import json, subprocess, sys\n"
                    "gc = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'], "
                    "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                    f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
                    "print(json.dumps({'type': 'turn_start'}), flush=True)\n"
                    "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop', "
                    "'usage': {'input': 3, 'output': 1, 'cacheRead': 0, 'cacheWrite': 0, 'totalTokens': 4}, "
                    "'content': [{'type': 'text', 'text': 'HANDOFF_OK'}]}}), flush=True)\n"
                    "print(json.dumps({'type': 'agent_end'}), flush=True)\n"
                ),
                encoding="utf-8",
            )
            os.chmod(fake_pi, 0o755)
            old_has = server.CellmateJob._has_other_pgid_members
            old_env = os.environ.copy()
            try:
                # Simulate non-atomic /proc scan missing a newly spawned child B after A exited.
                server.CellmateJob._has_other_pgid_members = lambda self, pgid, leader_pid: False  # type: ignore[method-assign]
                for k in list(os.environ):
                    if k.startswith("CELLMATE_"):
                        os.environ.pop(k, None)
                os.environ["CELLMATE_PROTOCOL"] = "openai-completions"
                os.environ["CELLMATE_BASE_URL"] = "http://127.0.0.1:9/v1"
                os.environ["CELLMATE_PI_BIN"] = str(fake_pi)
                res = server._handle_ask({"prompt": "hi", "model": "m", "wait_sec": 10})
                self.assertFalse(res["isError"], res)
                self.assertEqual(res["content"][0]["text"], "HANDOFF_OK")
                gc_pid = int(pid_file.read_text().strip())
                time.sleep(0.15)
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)
            finally:
                server.CellmateJob._has_other_pgid_members = old_has  # type: ignore[method-assign]
                os.environ.clear()
                os.environ.update(old_env)
                server._remove_log_dir()


if __name__ == "__main__":
    unittest.main()

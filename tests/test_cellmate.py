#!/usr/bin/env python3
"""Offline validation and MCP tests for Cellmate."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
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


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/v1/models") or self.path.startswith("/models"):
            body = json.dumps(
                {
                    "data": [
                        {"id": "gpt-6.2-sol"},
                        {"id": "deepseek/deepseek-reasoner"},
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


class CellmateTests(unittest.TestCase):
    def test_manifest_i18n_and_tools_have_no_reserved_words(self) -> None:
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "cellmate")
        self.assertEqual(manifest["kind"], "guest")
        shown = [manifest["name"], manifest["displayName"], manifest["description"]]
        for st in manifest["contributes"]["settings"]:
            shown.extend([st["title"], st["description"]])
        assert_no_reserved("plugin.json", json.dumps(shown, ensure_ascii=False))

        i18n = json.loads((ROOT / "i18n.json").read_text(encoding="utf-8"))
        self.assertEqual(set(REQUIRED_LOCALES) - set(i18n), set())
        for locale, entry in i18n.items():
            self.assertLessEqual(len(entry["displayName"]), 80)
            self.assertLessEqual(len(entry["description"]), 600)
            assert_no_reserved(f"i18n[{locale}]", json.dumps(entry, ensure_ascii=False))

        assert_no_reserved("server.TOOLS", json.dumps(server.TOOLS, ensure_ascii=False))

    def test_protocol_and_url_resolution(self) -> None:
        old = os.environ.copy()
        try:
            for k in list(os.environ):
                if k.startswith("CELLMATE_"):
                    os.environ.pop(k, None)

            os.environ["CELLMATE_PROTOCOL"] = "auto"
            os.environ["CELLMATE_BASE_URL"] = "https://api.anthropic.com/v1/"
            os.environ["CELLMATE_API_KEY"] = "sk-ant-test"
            cfg, err = server._resolve_runtime_config()
            self.assertIsNone(err)
            self.assertEqual(cfg.mode, "direct_settings")
            self.assertEqual(cfg.protocol, "anthropic-messages")
            self.assertEqual(cfg.base_url, "https://api.anthropic.com")

            os.environ["CELLMATE_BASE_URL"] = "https://openrouter.ai/api/v1"
            os.environ["CELLMATE_API_KEY"] = "sk-or-test"
            cfg, err = server._resolve_runtime_config()
            self.assertIsNone(err)
            self.assertEqual(cfg.protocol, "openai-completions")
            self.assertEqual(cfg.base_url, "https://openrouter.ai/api/v1")

            mid, merr = server._validate_model_id("deepseek/deepseek-reasoner", "gpt-5.4")
            self.assertIsNone(merr)
            self.assertEqual(mid, "deepseek/deepseek-reasoner")
            bad_mid, bad_err = server._validate_model_id("../etc/passwd", "gpt-5.4")
            self.assertIsNone(bad_mid)
            self.assertIsNotNone(bad_err)
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_mcp_stdio_roundtrip_direct_models_and_ask(self) -> None:
        httpd = HTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        with tempfile.TemporaryDirectory() as tmp:
            fake_pi = pathlib.Path(tmp) / ("mock_pi.py")
            fake_pi.write_text(
                (
                    "import json, os, sys\n"
                    "assert os.environ.get('CELLMATE_RUNTIME_KEY') == 'sk-mock-secret'\n"
                    "agent_dir = os.environ['PI_CODING_AGENT_DIR']\n"
                    "assert os.path.isfile(os.path.join(agent_dir, 'models.json'))\n"
                    "print(json.dumps({'type': 'session', 'id': 'sess-1'}))\n"
                    "print(json.dumps({'type': 'turn_start'}))\n"
                    "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop', "
                    "'usage': {'input': 10, 'output': 4, 'cacheRead': 0, 'cacheWrite': 0, 'totalTokens': 14}, "
                    "'content': [{'type': 'text', 'text': 'MOCK_CELLMATE_OK'}]}}))\n"
                    "print(json.dumps({'type': 'agent_end'}))\n"
                ),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["CELLMATE_PROTOCOL"] = "openai-completions"
            env["CELLMATE_BASE_URL"] = f"http://127.0.0.1:{port}/v1"
            env["CELLMATE_API_KEY"] = "sk-mock-secret"
            env["CELLMATE_CUSTOM_MODELS"] = "custom/local-model"
            env["CELLMATE_PI_BIN"] = sys.executable

            # Create wrapper command or test in-process handler if fake_pi isn't directly executable on Windows
            if os.name != "nt":
                os.chmod(fake_pi, 0o755)
            # Test server.py via MCP JSON-RPC for models & health regardless of OS binary shebang
            proc = subprocess.Popen(
                [sys.executable, "-u", str(ROOT / "server.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            assert proc.stdin and proc.stdout
            try:
                reqs = [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "cellmate_models", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "cellmate_health", "arguments": {}}},
                ]
                for r in reqs:
                    proc.stdin.write(json.dumps(r) + "\n")
                proc.stdin.flush()

                resps = {}
                for _ in reqs:
                    line = proc.stdout.readline()
                    obj = json.loads(line)
                    resps[obj["id"]] = obj

                self.assertEqual(resps[1]["result"]["serverInfo"]["name"], "cellmate")
                tool_names = [tool["name"] for tool in resps[2]["result"]["tools"]]
                self.assertEqual(
                    tool_names,
                    ["cellmate_ask", "cellmate_status", "cellmate_cancel", "cellmate_health", "cellmate_models"],
                )
                models_res = resps[3]["result"]
                self.assertFalse(models_res["isError"])
                models = models_res["structuredContent"]["models"]
                self.assertIn("gpt-6.2-sol", models)
                self.assertIn("deepseek/deepseek-reasoner", models)
                self.assertIn("custom/local-model", models)
                self.assertNotIn("sk-mock-secret", json.dumps(models_res))

                health_res = resps[4]["result"]
                self.assertFalse(health_res["isError"])
                self.assertTrue(health_res["structuredContent"]["api_key_configured"])
                self.assertNotIn("sk-mock-secret", json.dumps(health_res))
                assert_no_reserved("health_res", json.dumps(health_res, ensure_ascii=False))
            finally:
                proc.stdin.close()
                proc.stdout.close()
                proc.stderr.close()
                proc.wait(timeout=5)
                httpd.shutdown()
                httpd.server_close()

    @unittest.skipIf(os.name == "nt", "POSIX executable mock_pi test runs on Linux")
    def test_mcp_ask_direct_mock_pi_posix(self) -> None:
        httpd = HTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        with tempfile.TemporaryDirectory() as tmp:
            fake_pi = pathlib.Path(tmp) / "mock_pi"
            fake_pi.write_text(
                (
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys\n"
                    "assert os.environ.get('CELLMATE_RUNTIME_KEY') == 'sk-mock-secret'\n"
                    "agent_dir = os.environ['PI_CODING_AGENT_DIR']\n"
                    "models = json.loads(open(os.path.join(agent_dir, 'models.json')).read())\n"
                    "assert models['providers']['cellmate']['api'] == 'openai-completions'\n"
                    "assert models['providers']['cellmate']['models'][0]['id'] == 'deepseek/deepseek-reasoner'\n"
                    "print(json.dumps({'type': 'session', 'id': 'sess-1'}))\n"
                    "print(json.dumps({'type': 'turn_start'}))\n"
                    "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop', "
                    "'usage': {'input': 10, 'output': 4, 'cacheRead': 0, 'cacheWrite': 0, 'totalTokens': 14}, "
                    "'content': [{'type': 'text', 'text': 'MOCK_CELLMATE_ASK_OK'}]}}))\n"
                    "print(json.dumps({'type': 'agent_end'}))\n"
                ),
                encoding="utf-8",
            )
            os.chmod(fake_pi, 0o755)
            env = os.environ.copy()
            env["CELLMATE_PROTOCOL"] = "openai-completions"
            env["CELLMATE_BASE_URL"] = f"http://127.0.0.1:{port}/v1"
            env["CELLMATE_API_KEY"] = "sk-mock-secret"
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
            try:
                req = {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "cellmate_ask",
                        "arguments": {"prompt": "-dash check", "model": "deepseek/deepseek-reasoner", "wait_sec": 10},
                    },
                }
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                resp = json.loads(proc.stdout.readline())["result"]
                self.assertFalse(resp["isError"])
                self.assertEqual(resp["content"][0]["text"], "MOCK_CELLMATE_ASK_OK")
                self.assertEqual(resp["structuredContent"]["mode"], "direct_settings")
                self.assertNotIn("sk-mock-secret", json.dumps(resp))
            finally:
                proc.stdin.close()
                proc.stdout.close()
                proc.stderr.close()
                proc.wait(timeout=5)
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()

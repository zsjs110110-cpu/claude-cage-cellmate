#!/usr/bin/env python3
"""Stdio MCP server for Cellmate: multi-provider CLI model relay."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PINNED_PI_PKG = "@mariozechner/pi-coding-agent@0.73.1"

ALLOWED_BACKENDS = ("pi", "claude")
ALLOWED_PROTOCOLS = (
    "auto",
    "openai-responses",
    "openai-completions",
    "anthropic-messages",
    "google-generative-ai",
    "local-gateway",
)
DIRECT_PROTOCOLS = (
    "openai-responses",
    "openai-completions",
    "anthropic-messages",
    "google-generative-ai",
)
ALLOWED_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
ALLOWED_PERMISSION_MODES = ("default", "acceptEdits", "dontAsk", "bypassPermissions", "plan")

PI_TOOL_ALIASES = {
    "read": "read",
    "grep": "grep",
    "glob": "find",
    "find": "find",
    "ls": "ls",
    "bash": "bash",
    "edit": "edit",
    "write": "write",
}
CLAUDE_TOOL_ALIASES = {
    "read": "Read",
    "grep": "Grep",
    "glob": "Glob",
    "find": "Glob",
    "bash": "Bash",
    "edit": "Edit",
    "write": "Write",
}

_LOCAL_CCR_PI_BIN = "/usr/local/bin/pi-gpt"
_LOCAL_CCR_CLAUDE_BIN = "/usr/local/bin/claude-gpt"
_LOCAL_CCR_MODELS_BIN = "/usr/local/sbin/ccr-openai-models"
_LOCAL_CCR_TOKEN_PATH = "/etc/cage-ccr/client.token"
_LOCAL_CCR_SERVICE = "cage-ccr-openai.service"
_LOCAL_CCR_HEALTH_URL = "http://127.0.0.1:3456/health"
_LOCAL_CCR_MODELS_URL = "http://127.0.0.1:3456/v1/models"

_SYS_PI_BIN = "/opt/cage-pi/node_modules/.bin/pi"

JOB_LOG_DIR = "/tmp/cellmate-jobs"
MAX_MCP_WAIT_SEC = 50
DEFAULT_MCP_WAIT_SEC = 45
MAX_JOB_TIMEOUT_SEC = 1800
DEFAULT_JOB_TIMEOUT_SEC = 600
MAX_RETAINED_JOBS = 64

WRITE_LOCK = threading.Lock()
JOBS_LOCK = threading.Lock()
JOBS: dict[str, "CellmateJob"] = {}


def _default_backend() -> str:
    raw = os.environ.get("CELLMATE_CLI_BACKEND", "pi").strip().lower()
    return raw if raw in ALLOWED_BACKENDS else "pi"


def _default_effort() -> str:
    raw = os.environ.get("CELLMATE_DEFAULT_EFFORT", "medium").strip().lower()
    return raw if raw in ALLOWED_EFFORTS else "medium"


TOOLS = [
    {
        "name": "cellmate_ask",
        "description": (
            "Delegate a question or workspace task to an external or local model via a lightweight coding CLI "
            "(pi by default for minimal prompt overhead, or claude CLI). Supports OpenAI, Anthropic, Gemini, "
            "DeepSeek, OpenRouter, Ollama, OpenAI-compatible APIs, and local gateways with selectable model "
            "and reasoning effort. Waits up to wait_sec (default 45s, max 50s); if still running, returns "
            "status='running' with a job_id for cellmate_status."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["prompt"],
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The prompt or task instruction for the model CLI.",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Optional target model ID (call cellmate_models to inspect available IDs). "
                        "Omit to use the configured default model."
                    ),
                },
                "effort": {
                    "type": "string",
                    "enum": list(ALLOWED_EFFORTS),
                    "description": (
                        "Reasoning effort / thinking level (defaults to plugin setting, usually medium; "
                        "pi supports off/minimal/low/medium/high/xhigh)."
                    ),
                },
                "backend": {
                    "type": "string",
                    "enum": list(ALLOWED_BACKENDS),
                    "description": "CLI runtime: 'pi' (default, minimal prompt) or 'claude'.",
                },
                "tools": {
                    "type": "string",
                    "default": "read,grep,find,ls",
                    "description": (
                        "Comma-separated workspace tools to enable "
                        "(pi: read,grep,find,ls,bash,edit,write; empty string disables tools)."
                    ),
                },
                "allowed_tools": {
                    "type": "string",
                    "default": "Read,Grep,Glob",
                    "description": "Optional pre-allowed tools (used only when backend='claude').",
                },
                "permission_mode": {
                    "type": "string",
                    "enum": list(ALLOWED_PERMISSION_MODES),
                    "description": "Optional permission mode (used only when backend='claude').",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional working directory path.",
                },
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": MAX_JOB_TIMEOUT_SEC,
                    "default": DEFAULT_JOB_TIMEOUT_SEC,
                    "description": "Total background execution timeout in seconds (10-1800).",
                },
                "wait_sec": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_MCP_WAIT_SEC,
                    "default": DEFAULT_MCP_WAIT_SEC,
                    "description": (
                        "Seconds to wait synchronously before returning a running job_id "
                        "(0-50, default 45 to stay under MCP 60s request timeout)."
                    ),
                },
            },
        },
    },
    {
        "name": "cellmate_status",
        "description": (
            "Check or long-poll a background cellmate_ask job by job_id (waits up to wait_sec, "
            "default 45s, until completion). Omit job_id to list active and recent jobs."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Job ID returned by cellmate_ask when status='running'. Omit to list jobs.",
                },
                "wait_sec": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_MCP_WAIT_SEC,
                    "default": DEFAULT_MCP_WAIT_SEC,
                    "description": "Seconds to long-poll for job completion (0-50, default 45).",
                },
            },
        },
    },
    {
        "name": "cellmate_cancel",
        "description": "Terminate a running background cellmate_ask job and its child processes.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["job_id"],
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Job ID to cancel.",
                },
            },
        },
    },
    {
        "name": "cellmate_health",
        "description": "Check active routing mode, CLI runtime availability, endpoint connectivity, models, and active jobs.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    },
    {
        "name": "cellmate_models",
        "description": (
            "Fetch live available models from the active upstream endpoint (/models) and configured custom model IDs. "
            "In local gateway mode, can also sync newly discovered models."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "family": {
                    "type": "string",
                    "enum": ["auto", "all", "gpt6"],
                    "default": "auto",
                    "description": "Model filter: 'auto' (all in direct mode, gpt6 in local gateway), 'all', or 'gpt6'.",
                },
                "sync_gateway": {
                    "type": "boolean",
                    "default": True,
                    "description": "When true in local gateway mode, register newly discovered models into the gateway.",
                },
            },
        },
    },
]


@dataclass
class RuntimeConfig:
    mode: str  # "direct_settings" | "local_gateway" | "unconfigured"
    protocol: str  # direct protocol or "local-gateway"
    base_url: str
    api_key: str
    default_model: str
    custom_models: list[str]
    has_local_gateway: bool


def _local_gateway_available() -> bool:
    has_bin = os.path.isfile(_LOCAL_CCR_PI_BIN) or os.path.isfile(_LOCAL_CCR_CLAUDE_BIN)
    return has_bin and os.path.isfile(_LOCAL_CCR_TOKEN_PATH)


def _normalize_base_url(protocol: str, raw_url: str) -> tuple[str, str | None]:
    defaults = {
        "openai-responses": "https://api.openai.com/v1",
        "openai-completions": "https://api.openai.com/v1",
        "anthropic-messages": "https://api.anthropic.com",
        "google-generative-ai": "https://generativelanguage.googleapis.com/v1beta",
    }
    url = raw_url.strip().rstrip("/")
    if not url:
        return defaults.get(protocol, "https://api.openai.com/v1"), None
    if not (url.startswith("https://") or url.startswith("http://")) or re.search(r"[\s\x00-\x1f\x7f]", url):
        return "", "API Base URL must start with https:// or http:// and contain no whitespace."
    if protocol == "anthropic-messages" and url.endswith("/v1"):
        url = url[:-3]
    return url, None


def _parse_custom_models(raw: str) -> list[str]:
    out: list[str] = []
    for part in raw.split(","):
        mid = part.strip()
        if mid and mid not in out:
            out.append(mid)
    return out


def _infer_direct_protocol(base_url: str) -> str:
    lower = base_url.lower()
    if "anthropic" in lower:
        return "anthropic-messages"
    if "generativelanguage.googleapis.com" in lower:
        return "google-generative-ai"
    if not lower or "api.openai.com" in lower:
        return "openai-responses"
    return "openai-completions"


def _resolve_runtime_config() -> tuple[RuntimeConfig, str | None]:
    raw_proto = os.environ.get("CELLMATE_PROTOCOL", "auto").strip().lower() or "auto"
    raw_url = os.environ.get("CELLMATE_BASE_URL", "").strip()
    api_key = os.environ.get("CELLMATE_API_KEY", "").strip()
    env_default_model = os.environ.get("CELLMATE_DEFAULT_MODEL", "").strip()
    custom_models = _parse_custom_models(os.environ.get("CELLMATE_CUSTOM_MODELS", ""))
    has_local = _local_gateway_available()

    if raw_proto not in ALLOWED_PROTOCOLS:
        raw_proto = "auto"

    if raw_proto == "local-gateway":
        default_model = env_default_model or "gpt-6.3-astra"
        cfg = RuntimeConfig(
            mode="local_gateway" if has_local else "unconfigured",
            protocol="local-gateway",
            base_url="http://127.0.0.1:3456/v1",
            api_key="",
            default_model=default_model,
            custom_models=custom_models,
            has_local_gateway=has_local,
        )
        err = None if has_local else "local-gateway protocol selected, but local gateway binaries were not found."
        return cfg, err

    if raw_proto in DIRECT_PROTOCOLS or raw_url or api_key:
        proto = raw_proto if raw_proto in DIRECT_PROTOCOLS else _infer_direct_protocol(raw_url)
        norm_url, url_err = _normalize_base_url(proto, raw_url)
        if url_err:
            return (
                RuntimeConfig("unconfigured", proto, "", api_key, env_default_model, custom_models, has_local),
                url_err,
            )
        fallback_by_proto = {
            "openai-responses": "gpt-5.4",
            "openai-completions": "gpt-5.4",
            "anthropic-messages": "claude-sonnet-4-6",
            "google-generative-ai": "gemini-2.5-pro",
        }
        default_model = env_default_model or (custom_models[0] if custom_models else fallback_by_proto[proto])
        return (
            RuntimeConfig("direct_settings", proto, norm_url, api_key, default_model, custom_models, has_local),
            None,
        )

    if has_local:
        return (
            RuntimeConfig(
                mode="local_gateway",
                protocol="local-gateway",
                base_url="http://127.0.0.1:3456/v1",
                api_key="",
                default_model=env_default_model or "gpt-6.3-astra",
                custom_models=custom_models,
                has_local_gateway=True,
            ),
            None,
        )

    return (
        RuntimeConfig("unconfigured", "auto", "", "", env_default_model, custom_models, False),
        "Configure API Key and/or API Base URL in plugin settings before calling models.",
    )


def _find_pi_command() -> tuple[list[str] | None, str]:
    custom = os.environ.get("CELLMATE_PI_BIN", "").strip()
    if custom and os.access(custom, os.X_OK):
        return [custom], custom
    if os.access(_SYS_PI_BIN, os.X_OK):
        return [_SYS_PI_BIN], _SYS_PI_BIN
    which_pi = shutil.which("pi")
    if which_pi:
        return [which_pi], which_pi
    which_npx = shutil.which("npx")
    if which_npx:
        return [which_npx, "--yes", PINNED_PI_PKG], f"npx:{PINNED_PI_PKG}"
    return None, "missing"


def _find_claude_binary(mode: str) -> str | None:
    custom = os.environ.get("CELLMATE_CLAUDE_BIN", "").strip()
    if custom and os.access(custom, os.X_OK):
        return custom
    if mode == "local_gateway" and os.access(_LOCAL_CCR_CLAUDE_BIN, os.X_OK):
        return _LOCAL_CCR_CLAUDE_BIN
    return shutil.which("claude")


def _upstream_headers(protocol: str, api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "cellmate-mcp/0.4.1"}
    if not api_key:
        return headers
    if protocol == "anthropic-messages":
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
    elif protocol == "google-generative-ai":
        headers["x-goog-api-key"] = api_key
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _models_endpoint(protocol: str, base_url: str) -> str:
    if protocol == "anthropic-messages":
        return f"{base_url}/v1/models"
    return f"{base_url}/models"


def _parse_models_payload(payload: Any) -> list[str]:
    ids: list[str] = []
    if not isinstance(payload, dict):
        return ids
    data_list = payload.get("data")
    if isinstance(data_list, list):
        for item in data_list:
            mid = item.get("id") if isinstance(item, dict) else None
            if isinstance(mid, str) and mid.strip():
                clean = mid.strip()
                if clean not in ids:
                    ids.append(clean)
    models_list = payload.get("models")
    if isinstance(models_list, list):
        for item in models_list:
            raw = (item.get("name") or item.get("id")) if isinstance(item, dict) else None
            if isinstance(raw, str) and raw.strip():
                clean = raw.strip()
                if clean.startswith("models/"):
                    clean = clean[len("models/") :]
                if clean not in ids:
                    ids.append(clean)
    return ids


def _fetch_direct_models(cfg: RuntimeConfig) -> tuple[list[str], str | None]:
    endpoint = _models_endpoint(cfg.protocol, cfg.base_url)
    req = urllib.request.Request(endpoint, headers=_upstream_headers(cfg.protocol, cfg.api_key))
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = _parse_models_payload(json.loads(raw))
        return parsed, None
    except urllib.error.HTTPError as exc:
        return [], f"HTTP {exc.code} from {endpoint}"
    except Exception as exc:
        return [], str(exc)


def _prepare_pi_direct_dir(cfg: RuntimeConfig, model: str) -> str:
    agent_dir = tempfile.mkdtemp(prefix="cellmate-pi-")
    os.chmod(agent_dir, 0o700)
    settings_obj = {
        "compaction": {
            "enabled": True,
            "reserveTokens": 16384,
            "keepRecentTokens": 20000,
        },
        "quietStartup": True,
    }
    with open(os.path.join(agent_dir, "settings.json"), "w", encoding="utf-8") as fh:
        json.dump(settings_obj, fh, ensure_ascii=False, indent=2)

    all_ids = [model] + [m for m in cfg.custom_models if m != model]
    model_defs = [
        {
            "id": mid,
            "name": mid,
            "reasoning": True,
            "input": ["text", "image"],
            "contextWindow": 278528,
            "maxTokens": 32768,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        }
        for mid in all_ids
    ]
    models_obj = {
        "providers": {
            "cellmate": {
                "baseUrl": cfg.base_url,
                "api": cfg.protocol,
                "apiKey": "CELLMATE_RUNTIME_KEY",
                "models": model_defs,
            }
        }
    }
    with open(os.path.join(agent_dir, "models.json"), "w", encoding="utf-8") as fh:
        json.dump(models_obj, fh, ensure_ascii=False, indent=2)
    return agent_dir


class CellmateJob:
    """Tracks one background CLI invocation with live JSONL and stderr capture."""

    def __init__(
        self,
        job_id: str,
        cmd: list[str],
        env: dict[str, str],
        cwd: str | None,
        model: str,
        effort: str,
        timeout_sec: int,
        backend: str = "pi",
        mode: str = "direct_settings",
        temp_dir: str | None = None,
    ) -> None:
        self.job_id = job_id
        self.cmd = cmd
        self.env = env
        self.cwd = cwd
        self.model = model
        self.effort = effort
        self.timeout_sec = timeout_sec
        self.backend = backend
        self.mode = mode
        self.temp_dir = temp_dir
        self.created_at = time.time()
        self.finished_at: float | None = None
        self.status = "starting"
        self.exit_code: int | None = None
        self.proc: subprocess.Popen[str] | None = None
        self.done_event = threading.Event()
        self.lock = threading.Lock()
        self.assistant_texts: list[str] = []
        self.turns_seen = 0
        self.last_event = "starting"
        self.final_result: dict[str, Any] | None = None
        self.pi_agent_end_seen = False
        self.pi_last_stop_reason: str | None = None
        self.pi_last_error: str | None = None
        self.pi_session_id: str | None = None
        self.pi_usage: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "total_tokens": 0,
        }
        self.pi_total_cost_usd = 0.0
        self.stderr_tail: deque[str] = deque(maxlen=60)
        self.stdout_tail: deque[str] = deque(maxlen=40)
        self.launch_error: str | None = None
        self.cancel_requested = False
        self.log_path = os.path.join(JOB_LOG_DIR, f"{job_id}.log")
        self._log_file: Any = None

    def _cleanup_temp(self) -> None:
        if self.temp_dir:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None

    def start(self) -> None:
        try:
            os.makedirs(JOB_LOG_DIR, mode=0o700, exist_ok=True)
            self._log_file = open(self.log_path, "w", encoding="utf-8", errors="replace")
        except Exception:
            self._log_file = None

        try:
            self.proc = subprocess.Popen(
                self.cmd,
                env=self.env,
                cwd=self.cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
        except Exception as exc:
            with self.lock:
                self.status = "failed"
                self.launch_error = f"Error launching {self.backend} CLI: {exc}"
                self.finished_at = time.time()
            self._close_log()
            self._cleanup_temp()
            self.done_event.set()
            return

        with self.lock:
            self.status = "running"

        t_out = threading.Thread(target=self._read_stdout, daemon=True)
        t_err = threading.Thread(target=self._read_stderr, daemon=True)
        t_wait = threading.Thread(target=self._wait_proc, args=(t_out, t_err), daemon=True)
        t_out.start()
        t_err.start()
        t_wait.start()

    def _log_line(self, tag: str, line: str) -> None:
        if self._log_file is None:
            return
        try:
            with self.lock:
                if self._log_file is not None:
                    self._log_file.write(f"[{tag}] {line}\n")
                    self._log_file.flush()
        except Exception:
            pass

    def _close_log(self) -> None:
        with self.lock:
            if self._log_file is not None:
                try:
                    self._log_file.close()
                except Exception:
                    pass
                self._log_file = None

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            self._log_line("out", line)
            with self.lock:
                self.stdout_tail.append(line[:500])
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                obj = json.loads(stripped)
            except Exception:
                continue
            t = obj.get("type")
            with self.lock:
                if self.backend == "pi":
                    self._handle_pi_event_locked(obj, t)
                else:
                    self._handle_claude_event_locked(obj, t)

    def _handle_claude_event_locked(self, obj: dict[str, Any], t: Any) -> None:
        if t == "system":
            self.last_event = f"system:{obj.get('subtype', 'init')}"
        elif t == "assistant":
            self.turns_seen += 1
            blocks = obj.get("message", {}).get("content", [])
            if isinstance(blocks, list):
                for blk in blocks:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text":
                        txt = blk.get("text", "")
                        if txt:
                            self.assistant_texts.append(txt)
                            self.last_event = f"assistant_text(len={len(txt)})"
                    elif btype == "tool_use":
                        self.last_event = f"tool_use:{blk.get('name', 'unknown')}"
        elif t == "user":
            self.last_event = "tool_result"
        elif t == "result":
            self.final_result = obj
            self.last_event = f"result:{obj.get('subtype', 'done')}"

    def _handle_pi_event_locked(self, obj: dict[str, Any], t: Any) -> None:
        if t == "session":
            self.pi_session_id = obj.get("id")
            self.last_event = "session"
        elif t == "turn_start":
            self.turns_seen += 1
            self.last_event = f"turn_start:{self.turns_seen}"
        elif t == "tool_execution_start":
            self.last_event = f"tool_use:{obj.get('toolName', 'unknown')}"
        elif t == "tool_execution_end":
            self.last_event = f"tool_result:{obj.get('toolName', 'unknown')}"
        elif t == "compaction_start":
            self.last_event = f"compaction:{obj.get('reason', 'threshold')}"
        elif t == "message_end":
            msg = obj.get("message") or {}
            if msg.get("role") == "assistant":
                self.pi_last_stop_reason = msg.get("stopReason")
                if msg.get("errorMessage"):
                    self.pi_last_error = str(msg.get("errorMessage"))
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    self.pi_usage["input_tokens"] += int(usage.get("input") or 0)
                    self.pi_usage["output_tokens"] += int(usage.get("output") or 0)
                    self.pi_usage["cache_read_input_tokens"] += int(usage.get("cacheRead") or 0)
                    self.pi_usage["cache_creation_input_tokens"] += int(usage.get("cacheWrite") or 0)
                    self.pi_usage["total_tokens"] += int(usage.get("totalTokens") or 0)
                    cost = usage.get("cost")
                    if isinstance(cost, dict) and isinstance(cost.get("total"), (int, float)):
                        self.pi_total_cost_usd += float(cost["total"])
                blocks = msg.get("content") or []
                if isinstance(blocks, list):
                    for blk in blocks:
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            txt = blk.get("text", "")
                            if txt:
                                self.assistant_texts.append(txt)
                                self.last_event = f"assistant_text(len={len(txt)})"
        elif t == "agent_end":
            self.pi_agent_end_seen = True
            self.last_event = "agent_end"

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for raw in self.proc.stderr:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            self._log_line("err", line)
            with self.lock:
                self.stderr_tail.append(line[:500])

    def _kill_process_group(self) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            pgid = os.getpgid(proc.pid)
        except Exception:
            pgid = None
        try:
            if pgid is not None:
                os.killpg(pgid, signal.SIGTERM)
            else:
                proc.terminate()
        except Exception:
            pass
        deadline = time.time() + 2.0
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.1)
        if proc.poll() is None:
            try:
                if pgid is not None:
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                pass

    def _wait_proc(self, t_out: threading.Thread, t_err: threading.Thread) -> None:
        assert self.proc is not None
        try:
            timed_out = False
            try:
                rc = self.proc.wait(timeout=self.timeout_sec)
            except subprocess.TimeoutExpired:
                timed_out = True
                self._kill_process_group()
                rc = self.proc.wait()

            t_out.join(timeout=5.0)
            t_err.join(timeout=5.0)
            self._close_log()

            with self.lock:
                self.exit_code = rc
                self.finished_at = time.time()
                if self.cancel_requested:
                    self.status = "cancelled"
                elif timed_out:
                    self.status = "timed_out"
                elif self.backend == "pi":
                    empty_zero_resp = (
                        not self.assistant_texts
                        and self.pi_usage["total_tokens"] == 0
                        and self.pi_last_stop_reason == "stop"
                    )
                    if (
                        rc == 0
                        and self.pi_agent_end_seen
                        and self.pi_last_stop_reason not in ("error", "aborted")
                        and not empty_zero_resp
                    ):
                        self.status = "completed"
                    else:
                        if empty_zero_resp and not self.pi_last_error:
                            self.pi_last_error = (
                                "Empty assistant response with 0 tokens (upstream/gateway inline error or exhausted quota)."
                            )
                        self.status = "failed"
                elif self.final_result and not self.final_result.get("is_error", False):
                    self.status = "completed"
                else:
                    self.status = "failed"
        finally:
            self._cleanup_temp()
            self.done_event.set()

    def cancel(self) -> None:
        with self.lock:
            if self.done_event.is_set():
                return
            self.cancel_requested = True
            self.last_event = "cancelling"
        self._kill_process_group()

    def build_response(self) -> dict[str, Any]:
        with self.lock:
            elapsed_sec = round((self.finished_at or time.time()) - self.created_at, 2)
            stderr_list = list(self.stderr_tail)
            merged_text = "\n\n".join(self.assistant_texts).strip()
            fr = self.final_result

            if self.status in ("starting", "running"):
                payload = {
                    "ok": True,
                    "status": self.status,
                    "job_id": self.job_id,
                    "mode": self.mode,
                    "backend": self.backend,
                    "model_requested": self.model,
                    "effort_requested": self.effort,
                    "elapsed_sec": elapsed_sec,
                    "turns_seen": self.turns_seen,
                    "last_event": self.last_event,
                    "partial_text_preview": merged_text[-1000:] if merged_text else "",
                    "stderr_tail": stderr_list[-10:],
                    "log_path": self.log_path,
                    "next_action": "Call cellmate_status with this job_id to continue waiting.",
                }
                return {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "structuredContent": payload,
                    "isError": False,
                }

            if self.launch_error:
                return {"content": [{"type": "text", "text": self.launch_error}], "isError": True}

            if self.backend == "pi":
                ok = self.status == "completed"
                raw_err = self.pi_last_error if not ok else None
                structured: dict[str, Any] = {
                    "ok": ok,
                    "status": self.status,
                    "mode": self.mode,
                    "backend": self.backend,
                    "job_id": self.job_id,
                    "text": merged_text,
                    "num_turns": self.turns_seen,
                    "duration_ms": int(elapsed_sec * 1000),
                    "total_cost_usd": round(self.pi_total_cost_usd, 6) if self.pi_total_cost_usd else None,
                    "usage": self.pi_usage,
                    "session_id": self.pi_session_id,
                    "is_error": not ok,
                    "raw_error": raw_err,
                    "exit_code": self.exit_code,
                    "model_requested": self.model,
                    "effort_requested": self.effort,
                    "stderr_tail": stderr_list[-20:],
                    "log_path": self.log_path,
                }
            else:
                if not merged_text and fr:
                    merged_text = str(fr.get("result") or "").strip()

                ok = self.status == "completed"
                structured = {
                    "ok": ok,
                    "status": self.status,
                    "mode": self.mode,
                    "backend": self.backend,
                    "job_id": self.job_id,
                    "text": merged_text,
                    "num_turns": fr.get("num_turns") if fr else self.turns_seen,
                    "duration_ms": fr.get("duration_ms") if fr else int(elapsed_sec * 1000),
                    "total_cost_usd": fr.get("total_cost_usd") if fr else None,
                    "usage": fr.get("usage") if fr else None,
                    "session_id": fr.get("session_id") if fr else None,
                    "is_error": not ok,
                    "raw_error": fr.get("result") if (fr and fr.get("is_error")) else None,
                    "exit_code": self.exit_code,
                    "model_requested": self.model,
                    "effort_requested": self.effort,
                    "stderr_tail": stderr_list[-20:],
                    "log_path": self.log_path,
                }

            if not ok:
                err_parts: list[str] = [
                    f"{self.backend} {self.status} (job_id={self.job_id}, exit_code={self.exit_code}, elapsed={elapsed_sec}s)"
                ]
                if structured["raw_error"]:
                    err_parts.append(f"error: {structured['raw_error']}")
                if stderr_list:
                    err_parts.append("stderr:\n" + "\n".join(stderr_list[-15:]))
                elif not structured["raw_error"] and self.stdout_tail:
                    err_parts.append("stdout_tail:\n" + "\n".join(list(self.stdout_tail)[-10:]))
                if merged_text:
                    err_parts.append("partial_assistant_text:\n" + merged_text[-2000:])
                err_parts.append(f"log_path: {self.log_path}")
                return {
                    "content": [{"type": "text", "text": "\n\n".join(err_parts)}],
                    "structuredContent": structured,
                    "isError": True,
                }

            text_out = merged_text or "(empty assistant text)"
            return {
                "content": [{"type": "text", "text": text_out}],
                "structuredContent": structured,
                "isError": False,
            }

    def summary(self) -> dict[str, Any]:
        with self.lock:
            return {
                "job_id": self.job_id,
                "status": self.status,
                "mode": self.mode,
                "backend": self.backend,
                "model": self.model,
                "effort": self.effort,
                "elapsed_sec": round((self.finished_at or time.time()) - self.created_at, 2),
                "turns_seen": self.turns_seen,
                "last_event": self.last_event,
            }


def _prune_old_jobs_locked() -> None:
    if len(JOBS) < MAX_RETAINED_JOBS:
        return
    finished = [(jid, j.finished_at or j.created_at) for jid, j in JOBS.items() if j.done_event.is_set()]
    finished.sort(key=lambda item: item[1])
    while len(JOBS) >= MAX_RETAINED_JOBS and finished:
        jid, _ = finished.pop(0)
        JOBS.pop(jid, None)


def _clamp_int(val: Any, default: int, min_v: int, max_v: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        num = int(val)
    except Exception:
        return default
    return max(min_v, min(max_v, num))


def _map_tools(raw_tools: Any, backend: str) -> list[str]:
    if not isinstance(raw_tools, str) or not raw_tools.strip():
        return []
    table = PI_TOOL_ALIASES if backend == "pi" else CLAUDE_TOOL_ALIASES
    out: list[str] = []
    for item in raw_tools.split(","):
        tok = item.strip()
        if not tok:
            continue
        mapped = table.get(tok.lower(), tok)
        if mapped not in out:
            out.append(mapped)
    return out


def _validate_model_id(raw_model: Any, default_model: str) -> tuple[str | None, str | None]:
    candidate = raw_model if (isinstance(raw_model, str) and raw_model.strip()) else default_model
    if not isinstance(candidate, str) or not candidate.strip():
        return None, "Error: model must be a non-empty string."
    model = candidate.strip()
    if model.startswith("openai/") and "/" not in model[len("openai/") :]:
        model = model[len("openai/") :]
    if ".." in model or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model):
        return None, f"Error: invalid model name {candidate!r}."
    return model, None


def _build_pi_command(
    base_cmd: list[str],
    provider: str,
    model: str,
    effort: str,
    mapped_tools: list[str],
    prompt: str,
) -> list[str]:
    pi_thinking = "xhigh" if effort == "max" else effort
    cmd = list(base_cmd) + [
        "--provider",
        provider,
        "--model",
        model,
        "--thinking",
        pi_thinking,
        "--mode",
        "json",
        "--print",
        "--no-session",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--offline",
    ]
    if mapped_tools:
        cmd += ["--tools", ",".join(mapped_tools)]
    else:
        cmd.append("--no-tools")
    safe_prompt = ("\n" + prompt) if prompt.startswith(("-", "@")) else prompt
    cmd.append(safe_prompt)
    return cmd


def _handle_ask(args: dict[str, Any]) -> dict[str, Any]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return {"content": [{"type": "text", "text": "Error: prompt must be a non-empty string."}], "isError": True}

    cfg, cfg_err = _resolve_runtime_config()
    if cfg.mode == "unconfigured" or cfg_err:
        return {
            "content": [{"type": "text", "text": f"Configuration required: {cfg_err}"}],
            "isError": True,
        }

    backend = (args.get("backend") or _default_backend()).strip().lower()
    if backend not in ALLOWED_BACKENDS:
        return {"content": [{"type": "text", "text": f"Error: unsupported backend {backend}"}], "isError": True}

    model, model_err = _validate_model_id(args.get("model"), cfg.default_model)
    if model_err or not model:
        return {"content": [{"type": "text", "text": model_err or "Invalid model."}], "isError": True}

    effort = (args.get("effort") or _default_effort()).strip().lower()
    if effort not in ALLOWED_EFFORTS:
        return {"content": [{"type": "text", "text": f"Error: unsupported effort {effort}"}], "isError": True}

    permission_mode = args.get("permission_mode")
    if permission_mode is not None and permission_mode not in ALLOWED_PERMISSION_MODES:
        return {
            "content": [{"type": "text", "text": f"Error: unsupported permission_mode {permission_mode}"}],
            "isError": True,
        }

    default_tools = "read,grep,find,ls" if backend == "pi" else "Read,Grep,Glob"
    raw_tools = args.get("tools", default_tools)
    mapped_tools = _map_tools(raw_tools, backend)
    allowed_tools = args.get("allowed_tools", "Read,Grep,Glob")
    workdir = args.get("workdir")
    timeout_sec = _clamp_int(args.get("timeout_sec"), DEFAULT_JOB_TIMEOUT_SEC, 10, MAX_JOB_TIMEOUT_SEC)
    wait_sec = _clamp_int(args.get("wait_sec"), DEFAULT_MCP_WAIT_SEC, 0, MAX_MCP_WAIT_SEC)

    env = os.environ.copy()
    temp_dir: str | None = None

    if backend == "pi":
        if cfg.mode == "local_gateway":
            if not os.access(_LOCAL_CCR_PI_BIN, os.X_OK):
                return {"content": [{"type": "text", "text": "Local gateway pi runner is not executable."}], "isError": True}
            env["PI_TELEMETRY"] = "0"
            cmd = _build_pi_command([_LOCAL_CCR_PI_BIN], "ccr", model, effort, mapped_tools, prompt)
        else:
            pi_base, _ = _find_pi_command()
            if not pi_base:
                return {
                    "content": [{"type": "text", "text": "Error: neither pi binary nor npx was found in PATH."}],
                    "isError": True,
                }
            temp_dir = _prepare_pi_direct_dir(cfg, model)
            for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY"):
                env.pop(k, None)
            env["PI_CODING_AGENT_DIR"] = temp_dir
            env["PI_OFFLINE"] = "1"
            env["PI_TELEMETRY"] = "0"
            env["CELLMATE_RUNTIME_KEY"] = cfg.api_key or "cellmate-no-auth"
            cmd = _build_pi_command(pi_base, "cellmate", model, effort, mapped_tools, prompt)
    else:
        claude_bin = _find_claude_binary(cfg.mode)
        if not claude_bin:
            return {"content": [{"type": "text", "text": "Error: claude CLI was not found."}], "isError": True}
        claude_effort = "low" if effort in ("off", "minimal") else effort

        if cfg.mode == "local_gateway":
            env["CLAUDE_GPT_MODEL"] = f"openai/{model}"
            cmd = [claude_bin]
        else:
            if cfg.protocol != "anthropic-messages":
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"Direct mode with protocol={cfg.protocol} requires backend='pi'. "
                                "Switch protocol to anthropic-messages to use backend='claude'."
                            ),
                        }
                    ],
                    "isError": True,
                }
            env["ANTHROPIC_BASE_URL"] = cfg.base_url
            if cfg.api_key:
                env["ANTHROPIC_API_KEY"] = cfg.api_key
            env.pop("ANTHROPIC_AUTH_TOKEN", None)
            env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
            cmd = [claude_bin, "--model", model]

        cmd += [
            "-p",
            prompt,
            "--effort",
            claude_effort,
            "--autocompact",
            "256k",
            "--exclude-dynamic-system-prompt-sections",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if permission_mode:
            cmd += ["--permission-mode", permission_mode]
        if isinstance(raw_tools, str):
            cmd += ["--tools", ",".join(mapped_tools) if mapped_tools else ""]
        if isinstance(allowed_tools, str) and allowed_tools:
            cmd += ["--allowedTools", allowed_tools]

    cwd = workdir if isinstance(workdir, str) and workdir.strip() and os.path.isdir(workdir) else None
    job_id = uuid.uuid4().hex[:12]
    job = CellmateJob(
        job_id,
        cmd,
        env,
        cwd,
        model,
        effort,
        timeout_sec,
        backend=backend,
        mode=cfg.mode,
        temp_dir=temp_dir,
    )
    with JOBS_LOCK:
        _prune_old_jobs_locked()
        JOBS[job_id] = job

    job.start()
    if wait_sec > 0:
        job.done_event.wait(timeout=wait_sec)
    return job.build_response()


def _handle_job_status(args: dict[str, Any]) -> dict[str, Any]:
    job_id = args.get("job_id")
    if not job_id:
        with JOBS_LOCK:
            items = [j.summary() for j in JOBS.values()]
        items.sort(key=lambda x: x["elapsed_sec"])
        return {
            "content": [{"type": "text", "text": json.dumps({"jobs": items}, ensure_ascii=False, indent=2)}],
            "structuredContent": {"jobs": items},
            "isError": False,
        }

    if not isinstance(job_id, str):
        return {"content": [{"type": "text", "text": "Error: job_id must be a string."}], "isError": True}

    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        return {"content": [{"type": "text", "text": f"Error: unknown job_id {job_id}"}], "isError": True}

    wait_sec = _clamp_int(args.get("wait_sec"), DEFAULT_MCP_WAIT_SEC, 0, MAX_MCP_WAIT_SEC)
    if wait_sec > 0 and not job.done_event.is_set():
        job.done_event.wait(timeout=wait_sec)
    return job.build_response()


def _handle_job_cancel(args: dict[str, Any]) -> dict[str, Any]:
    job_id = args.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        return {"content": [{"type": "text", "text": "Error: job_id is required."}], "isError": True}
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        return {"content": [{"type": "text", "text": f"Error: unknown job_id {job_id}"}], "isError": True}

    job.cancel()
    job.done_event.wait(timeout=5.0)
    resp = job.build_response()
    if (resp.get("structuredContent") or {}).get("status") == "cancelled":
        resp["isError"] = False
    return resp


def _handle_health() -> dict[str, Any]:
    cfg, cfg_err = _resolve_runtime_config()
    _, pi_runtime = _find_pi_command()
    claude_runtime = _find_claude_binary(cfg.mode) or "missing"

    with JOBS_LOCK:
        active_jobs = [j.summary() for j in JOBS.values() if not j.done_event.is_set()]

    if cfg.mode == "local_gateway":
        svc = subprocess.run(
            ["systemctl", "is-active", _LOCAL_CCR_SERVICE],
            capture_output=True,
            text=True,
        ).stdout.strip()
        health: Any = None
        models: list[str] = []
        try:
            with urllib.request.urlopen(_LOCAL_CCR_HEALTH_URL, timeout=5) as r:
                health = json.loads(r.read().decode("utf-8"))
            with open(_LOCAL_CCR_TOKEN_PATH, "r", encoding="utf-8") as fh:
                tok = fh.read().strip()
            req = urllib.request.Request(_LOCAL_CCR_MODELS_URL, headers={"Authorization": "Bearer " + tok})
            with urllib.request.urlopen(req, timeout=5) as r:
                models = _parse_models_payload(json.loads(r.read().decode("utf-8")))
        except Exception as exc:
            health = {"error": str(exc)}

        data = {
            "ok": svc == "active",
            "mode": "local_gateway",
            "gateway_service_active": svc == "active",
            "health": health,
            "default_model": cfg.default_model,
            "default_effort": _default_effort(),
            "default_backend": _default_backend(),
            "pi_runtime": pi_runtime,
            "claude_runtime": claude_runtime,
            "models": models,
            "active_jobs": active_jobs,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
            "structuredContent": data,
            "isError": svc != "active",
        }

    if cfg.mode == "direct_settings":
        live_models, probe_err = _fetch_direct_models(cfg)
        combined = list(cfg.custom_models)
        for mid in live_models:
            if mid not in combined:
                combined.append(mid)
        ok = (probe_err is None) or bool(combined)
        data = {
            "ok": ok,
            "mode": "direct_settings",
            "protocol": cfg.protocol,
            "base_url": cfg.base_url,
            "api_key_configured": bool(cfg.api_key),
            "default_model": cfg.default_model,
            "default_effort": _default_effort(),
            "default_backend": _default_backend(),
            "pi_runtime": pi_runtime,
            "claude_runtime": claude_runtime,
            "models": combined,
            "probe_error": probe_err,
            "active_jobs": active_jobs,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
            "structuredContent": data,
            "isError": not ok,
        }

    data = {
        "ok": False,
        "mode": "unconfigured",
        "error": cfg_err or "Plugin settings are not configured yet.",
        "pi_runtime": pi_runtime,
        "claude_runtime": claude_runtime,
        "active_jobs": active_jobs,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
        "structuredContent": data,
        "isError": True,
    }


def _handle_list_models(args: dict[str, Any]) -> dict[str, Any]:
    cfg, cfg_err = _resolve_runtime_config()
    if cfg.mode == "unconfigured" or cfg_err:
        return {"content": [{"type": "text", "text": f"Configuration required: {cfg_err}"}], "isError": True}

    raw_family = args.get("family") or "auto"
    if raw_family not in ("auto", "all", "gpt6"):
        return {"content": [{"type": "text", "text": f"Error: invalid family {raw_family}"}], "isError": True}

    if cfg.mode == "local_gateway":
        family = "gpt6" if raw_family == "auto" else raw_family
        sync_gateway = bool(args.get("sync_gateway", True))
        with JOBS_LOCK:
            active_count = sum(1 for j in JOBS.values() if not j.done_event.is_set())
        deferred_active = sync_gateway and active_count > 0

        cmd = ["sudo", "-n", _LOCAL_CCR_MODELS_BIN, "--family", family]
        if sync_gateway and not deferred_active:
            cmd.append("--sync")
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
            )
        except Exception as exc:
            return {"content": [{"type": "text", "text": f"Failed to query upstream models: {exc}"}], "isError": True}

        out = proc.stdout.strip()
        try:
            payload = json.loads(out)
        except Exception:
            detail = proc.stderr.strip() or out or f"exit code {proc.returncode}"
            return {"content": [{"type": "text", "text": f"Failed to parse model list: {detail}"}], "isError": True}

        if deferred_active and isinstance(payload, dict):
            payload["sync_deferred_active_jobs"] = active_count

        is_err = proc.returncode != 0 or not payload.get("ok")
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "structuredContent": payload,
            "isError": is_err,
        }

    # Direct settings mode
    family = "all" if raw_family == "auto" else raw_family
    discovered, fetch_err = _fetch_direct_models(cfg)
    merged = list(cfg.custom_models)
    for mid in discovered:
        if mid not in merged:
            merged.append(mid)
    if family == "gpt6":
        merged = [m for m in merged if re.search(r"(^|/)gpt-(?:[6-9]|\d{2,})(?:[._-]|$)", m)]

    ok = (fetch_err is None) or bool(merged)
    payload = {
        "ok": ok,
        "mode": "direct_settings",
        "protocol": cfg.protocol,
        "base_url": cfg.base_url,
        "family": family,
        "count": len(merged),
        "models": merged,
        "custom_models": cfg.custom_models,
        "upstream_error": fetch_err,
    }
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "structuredContent": payload,
        "isError": not ok,
    }


def _write(obj: dict[str, Any]) -> None:
    raw = json.dumps(obj, ensure_ascii=False)
    with WRITE_LOCK:
        sys.stdout.write(raw + "\n")
        sys.stdout.flush()


def _dispatch_message(msg: dict[str, Any]) -> None:
    msg_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "initialize":
        req_ver = params.get("protocolVersion")
        ver = req_ver if req_ver in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        _write(
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": ver,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "cellmate", "version": "0.4.1"},
                },
            }
        )
        return
    if method in ("notifications/initialized", "notifications/cancelled"):
        return
    if method == "ping":
        if msg_id is not None:
            _write({"jsonrpc": "2.0", "id": msg_id, "result": {}})
        return
    if method == "tools/list":
        _write({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}})
        return
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "cellmate_ask":
            res = _handle_ask(args)
        elif name == "cellmate_status":
            res = _handle_job_status(args)
        elif name == "cellmate_cancel":
            res = _handle_job_cancel(args)
        elif name == "cellmate_health":
            res = _handle_health()
        elif name == "cellmate_models":
            res = _handle_list_models(args)
        else:
            res = {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
        _write({"jsonrpc": "2.0", "id": msg_id, "result": res})
        return
    if msg_id is not None:
        _write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as exc:
            _write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
            continue
        threading.Thread(target=_dispatch_message, args=(msg,), daemon=True).start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

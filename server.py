#!/usr/bin/env python3
"""Stdio MCP server for Cellmate: hardened multi-provider CLI model relay."""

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
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

VERSION = "0.4.5"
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
ALLOWED_PERMISSION_MODES = ("manual", "acceptEdits", "dontAsk", "plan")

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

DEFAULT_PI_TOOLS = "read,grep,find,ls"
DEFAULT_CLAUDE_TOOLS = "Read,Grep,Glob"
DEFAULT_LOCAL_GATEWAY_MODEL = "gpt-6.3-astra"

_LOCAL_CCR_PI_BIN = "/usr/local/bin/pi-gpt"
_LOCAL_CCR_CLAUDE_BIN = "/usr/local/bin/claude-gpt"
_LOCAL_CCR_MODELS_BIN = "/usr/local/sbin/ccr-openai-models"
_LOCAL_CCR_TOKEN_PATH = "/etc/cage-ccr/client.token"
_LOCAL_CCR_SERVICE = "cage-ccr-openai.service"
_LOCAL_CCR_HEALTH_URL = "http://127.0.0.1:3456/health"
_LOCAL_CCR_MODELS_URL = "http://127.0.0.1:3456/v1/models"
_SYS_PI_BIN = "/opt/cage-pi/node_modules/.bin/pi"

# Strict allowlist of non-secret OS variables passed into child CLI processes.
SAFE_BASE_ENV_KEYS = (
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "TERM",
    "NO_COLOR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "npm_config_registry",
    "npm_config_cache",
)

MAX_MCP_WAIT_SEC = 50
DEFAULT_MCP_WAIT_SEC = 45
MAX_JOB_TIMEOUT_SEC = 1800
DEFAULT_JOB_TIMEOUT_SEC = 600
MAX_RETAINED_JOBS = 64
MAX_CONCURRENT_JOBS = 8
MAX_MODELS_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_JOB_LOG_BYTES = 512 * 1024
MAX_JOB_STREAM_BYTES = 8 * 1024 * 1024
MAX_ASSISTANT_TEXT_CHARS = 512_000
MAX_REDIRECTS = 3

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(https?://)([^/\s:@]+):([^/\s@]+)@"), r"\1[REDACTED]:[REDACTED]@"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"',;]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (
        re.compile(
            r"(?i)([\"']?(?:x-api-key|x-goog-api-key|api[_-]?key|access[_-]?token|auth[_-]?token|authorization)[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)[^\s\"',;&}]+"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"([?&](?:key|api_key|token|access_token)=)[^&#\s]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
)

WRITE_LOCK = threading.Lock()
JOBS_LOCK = threading.Lock()
LOG_DIR_LOCK = threading.Lock()

JOBS: dict[str, "CellmateJob"] = {}
REQUEST_TO_JOB: dict[Any, str] = {}
_JOB_LOG_DIR: str | None = None
_SHUTTING_DOWN = False

TOOLS = [
    {
        "name": "cellmate_ask",
        "description": (
            "Delegate a question or workspace task to an external or local model via a lightweight coding CLI "
            "(pi by default for minimal prompt overhead, or claude CLI for anthropic-messages endpoints). "
            "Supports OpenAI, Anthropic, Gemini, DeepSeek, OpenRouter, Ollama, and OpenAI-compatible APIs "
            "with selectable model and reasoning effort. Defaults to read-only workspace tools (read,grep,find,ls). "
            "Waits up to wait_sec (default 45s, max 50s); if still running, returns status='running' with a job_id "
            "for cellmate_status."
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
                    "description": "CLI runtime: 'pi' (default, minimal prompt) or 'claude' (anthropic-messages only).",
                },
                "tools": {
                    "type": "string",
                    "default": DEFAULT_PI_TOOLS,
                    "description": (
                        "Comma-separated workspace tools from the strict allowlist "
                        "(pi: read,grep,find,ls,bash,edit,write; claude: Read,Grep,Glob,Bash,Edit,Write; "
                        "empty string disables all tools)."
                    ),
                },
                "allowed_tools": {
                    "type": "string",
                    "description": (
                        "Optional comma-separated pre-allowed tool subset (used only when backend='claude' "
                        "and tools is non-empty)."
                    ),
                },
                "permission_mode": {
                    "type": "string",
                    "enum": list(ALLOWED_PERMISSION_MODES),
                    "description": "Optional permission mode (used only when backend='claude').",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional existing directory path used as the CLI working directory.",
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
        "description": "Terminate a running background cellmate_ask job and its process group.",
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
        "description": "Check plugin version, active configuration, CLI runtime availability, endpoint reachability, models, and active jobs.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    },
    {
        "name": "cellmate_models",
        "description": (
            "Read-only query of live available models from the configured upstream endpoint (/models) "
            "and configured custom model IDs. In local_gateway mode, sync_gateway=true can optionally sync."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Optional case-insensitive substring filter for model IDs.",
                },
                "family": {
                    "type": "string",
                    "enum": ["all", "gpt6"],
                    "default": "all",
                    "description": "Optional model family filter (used in local_gateway mode).",
                },
                "sync_gateway": {
                    "type": "boolean",
                    "default": False,
                    "description": "Optional (local_gateway mode only): register newly discovered models into the local gateway.",
                },
            },
        },
    },
]


@dataclass
class RuntimeConfig:
    mode: str  # "direct" | "unconfigured"
    protocol: str
    base_url: str
    api_key: str
    default_model: str
    custom_models: list[str]


def _ensure_log_dir() -> str | None:
    global _JOB_LOG_DIR
    with LOG_DIR_LOCK:
        if _JOB_LOG_DIR and os.path.isdir(_JOB_LOG_DIR):
            return _JOB_LOG_DIR
        try:
            path = tempfile.mkdtemp(prefix="cellmate-jobs-")
            if os.name != "nt":
                os.chmod(path, 0o700)
            _JOB_LOG_DIR = path
            return path
        except Exception:
            return None


def _remove_log_dir() -> None:
    global _JOB_LOG_DIR
    with LOG_DIR_LOCK:
        if _JOB_LOG_DIR:
            shutil.rmtree(_JOB_LOG_DIR, ignore_errors=True)
            _JOB_LOG_DIR = None


def _secret_variants(secrets: tuple[str, ...] | list[str]) -> list[str]:
    out: list[str] = []
    for raw in secrets:
        s = (raw or "").strip()
        if len(s) < 6:
            continue
        for variant in (s, urllib.parse.quote(s, safe="")):
            if variant and variant not in out:
                out.append(variant)
    out.sort(key=len, reverse=True)
    return out


def _redact_secrets(text: str, extra_secrets: tuple[str, ...] | list[str] = ()) -> str:
    if not isinstance(text, str) or not text:
        return ""
    out = text
    for sec in _secret_variants(extra_secrets):
        out = out.replace(sec, "[REDACTED]")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _redact_url(raw_url: str) -> str:
    if not isinstance(raw_url, str) or not raw_url:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "[invalid-url]"
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = parsed.port
        except ValueError:
            return "[invalid-url]"
        netloc = f"{host}:{port}" if port is not None else host
        return f"{parsed.scheme}://{netloc}{parsed.path}"
    except Exception:
        return "[invalid-url]"


def _origin_of(url: str) -> tuple[str, str, int] | None:
    try:
        parsed = urllib.parse.urlparse(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if scheme not in ("http", "https") or not host:
            return None
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else 80
        return (scheme, host, port)
    except Exception:
        return None


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Blocks cross-origin redirects and protocol downgrades so credentials cannot leak."""

    def __init__(self, allowed_origin: tuple[str, str, int], max_redirects: int = MAX_REDIRECTS) -> None:
        super().__init__()
        self._allowed_origin = allowed_origin
        self._max_redirects = max_redirects
        self._count = 0

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        self._count += 1
        if self._count > self._max_redirects:
            raise urllib.error.HTTPError(
                _redact_url(newurl), code, "Too many redirects", headers, fp
            )
        target_origin = _origin_of(newurl)
        if target_origin != self._allowed_origin:
            raise urllib.error.HTTPError(
                _redact_url(newurl),
                code,
                "Cross-origin redirect refused to protect credentials",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _is_executable_file(path: str) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _default_backend() -> str:
    raw = os.environ.get("CELLMATE_CLI_BACKEND", "pi").strip().lower()
    return raw if raw in ALLOWED_BACKENDS else "pi"


def _default_effort() -> str:
    raw = os.environ.get("CELLMATE_DEFAULT_EFFORT", "medium").strip().lower()
    return raw if raw in ALLOWED_EFFORTS else "medium"


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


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
    if re.search(r"[\s\x00-\x1f\x7f]", url):
        return "", "API Base URL must not contain whitespace or control characters."
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return "", "API Base URL is not valid."
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return "", "API Base URL must start with https:// or http:// and include a valid host."
    if parsed.username is not None or parsed.password is not None:
        return "", "API Base URL must not embed credentials; use the API Key setting instead."
    if parsed.params or ";" in parsed.path or parsed.query or parsed.fragment:
        return "", "API Base URL must not include path parameters, query strings, or fragments; use the API Key setting instead."
    try:
        _ = parsed.port
    except ValueError:
        return "", "API Base URL contains an invalid port number."

    clean_path = parsed.path.rstrip("/")
    if protocol == "anthropic-messages" and clean_path.endswith("/v1"):
        clean_path = clean_path[:-3]
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return f"{parsed.scheme.lower()}://{netloc}{clean_path}", None


def _parse_custom_models(raw: str) -> list[str]:
    out: list[str] = []
    for part in raw.split(","):
        mid = part.strip()
        if mid and mid not in out:
            out.append(mid)
    return out


def _infer_direct_protocol(base_url: str) -> str:
    try:
        host = (urllib.parse.urlparse(base_url).hostname or "").lower()
    except Exception:
        host = ""
    if host == "api.anthropic.com" or host.endswith(".anthropic.com"):
        return "anthropic-messages"
    if host == "generativelanguage.googleapis.com":
        return "google-generative-ai"
    if not host or host == "api.openai.com" or host.endswith(".openai.com"):
        return "openai-responses"
    return "openai-completions"


def _local_gateway_available() -> bool:
    has_wrapper = _is_executable_file(_LOCAL_CCR_PI_BIN) or _is_executable_file(_LOCAL_CCR_CLAUDE_BIN)
    return has_wrapper and os.path.isfile(_LOCAL_CCR_TOKEN_PATH)


def _read_local_gateway_token() -> str:
    try:
        with open(_LOCAL_CCR_TOKEN_PATH, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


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
        if not has_local:
            return (
                RuntimeConfig("unconfigured", "local-gateway", "", "", env_default_model, custom_models),
                "local-gateway protocol selected, but local gateway wrappers or token were not found.",
            )
        return (
            RuntimeConfig(
                "local_gateway",
                "local-gateway",
                "http://127.0.0.1:3456/v1",
                "",
                env_default_model or DEFAULT_LOCAL_GATEWAY_MODEL,
                custom_models,
            ),
            None,
        )

    if raw_proto in DIRECT_PROTOCOLS or raw_url or api_key:
        proto = raw_proto if raw_proto in DIRECT_PROTOCOLS else _infer_direct_protocol(raw_url)
        norm_url, url_err = _normalize_base_url(proto, raw_url)
        if url_err:
            return (
                RuntimeConfig("unconfigured", proto, "", api_key, env_default_model, custom_models),
                url_err,
            )
        return (
            RuntimeConfig("direct", proto, norm_url, api_key, env_default_model, custom_models),
            None,
        )

    if has_local:
        return (
            RuntimeConfig(
                "local_gateway",
                "local-gateway",
                "http://127.0.0.1:3456/v1",
                "",
                env_default_model or DEFAULT_LOCAL_GATEWAY_MODEL,
                custom_models,
            ),
            None,
        )

    return (
        RuntimeConfig("unconfigured", "auto", "", "", env_default_model, custom_models),
        "Configure API Base URL and/or API Key in plugin settings before calling models.",
    )


def _build_minimal_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in SAFE_BASE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def _find_pi_command() -> tuple[list[str] | None, str]:
    custom = os.environ.get("CELLMATE_PI_BIN", "").strip()
    if custom:
        if _is_executable_file(custom):
            return [custom], custom
        return None, f"invalid CELLMATE_PI_BIN: {custom}"
    if _is_executable_file(_SYS_PI_BIN):
        return [_SYS_PI_BIN], _SYS_PI_BIN
    which_pi = shutil.which("pi")
    if which_pi and _is_executable_file(which_pi):
        return [which_pi], which_pi
    which_npx = shutil.which("npx")
    if which_npx and _is_executable_file(which_npx):
        return [which_npx, "--yes", "--package", PINNED_PI_PKG, "--", "pi"], f"npx:{PINNED_PI_PKG}"
    return None, "missing"


def _find_claude_binary() -> tuple[str | None, str | None]:
    custom = os.environ.get("CELLMATE_CLAUDE_BIN", "").strip()
    if custom:
        if _is_executable_file(custom):
            return custom, None
        return None, f"Error: configured CELLMATE_CLAUDE_BIN is not an executable file: {custom}"
    found = shutil.which("claude")
    if found and _is_executable_file(found):
        return found, None
    return None, "Error: claude CLI was not found."


def _upstream_headers(protocol: str, api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": f"cellmate-mcp/{VERSION}"}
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
    origin = _origin_of(endpoint)
    if origin is None:
        return [], "Configured API Base URL is invalid."
    safe_endpoint = _redact_url(endpoint)
    secrets = (cfg.api_key,) if cfg.api_key else ()
    opener = urllib.request.build_opener(_SameOriginRedirectHandler(origin))
    req = urllib.request.Request(endpoint, headers=_upstream_headers(cfg.protocol, cfg.api_key))
    try:
        with opener.open(req, timeout=12) as resp:
            raw_bytes = resp.read(MAX_MODELS_RESPONSE_BYTES + 1)
        if len(raw_bytes) > MAX_MODELS_RESPONSE_BYTES:
            return [], f"Model list response exceeded {MAX_MODELS_RESPONSE_BYTES} bytes from {safe_endpoint}"
        parsed = _parse_models_payload(json.loads(raw_bytes.decode("utf-8", errors="replace")))
        return parsed, None
    except urllib.error.HTTPError as exc:
        msg = _redact_secrets(str(exc.reason or ""), secrets)
        return [], f"HTTP {exc.code} from {safe_endpoint}" + (f": {msg}" if msg else "")
    except Exception as exc:
        return [], _redact_secrets(str(exc), secrets)


def _prepare_pi_direct_dir(cfg: RuntimeConfig, model: str, effort: str) -> str:
    agent_dir = tempfile.mkdtemp(prefix="cellmate-pi-")
    try:
        if os.name != "nt":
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
                "reasoning": effort != "off",
                "input": ["text"],
                "contextWindow": 128000,
                "maxTokens": 16384,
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
    except Exception:
        shutil.rmtree(agent_dir, ignore_errors=True)
        raise


def _open_private_log(job_id: str) -> tuple[str | None, Any]:
    log_dir = _ensure_log_dir()
    if not log_dir:
        return None, None
    path = os.path.join(log_dir, f"{job_id}.log")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
        return path, os.fdopen(fd, "w", encoding="utf-8", errors="replace")
    except Exception:
        return None, None


class CellmateJob:
    """Tracks one background CLI invocation with bounded, redacted capture and full group cleanup."""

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
        temp_dir: str | None = None,
        stdin_payload: str | None = None,
        secrets: tuple[str, ...] = (),
        request_id: Any = None,
    ) -> None:
        self.job_id = job_id
        self.cmd = cmd
        self.env = env
        self.cwd = cwd
        self.model = model
        self.effort = effort
        self.timeout_sec = timeout_sec
        self.backend = backend
        self.temp_dir = temp_dir
        self.stdin_payload = stdin_payload
        self.secrets = secrets
        self.request_id = request_id
        self.created_at = time.time()
        self.finished_at: float | None = None
        self.status = "starting"
        self.exit_code: int | None = None
        self.proc: subprocess.Popen[str] | None = None
        self._pgid: int | None = None
        self._pgid_lock = threading.Lock()
        self.done_event = threading.Event()
        self.lock = threading.Lock()
        self.assistant_texts: list[str] = []
        self._assistant_chars = 0
        self._assistant_truncated = False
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
        self.log_path: str | None = None
        self._log_file: Any = None
        self._log_bytes = 0
        self._log_truncated = False

    def _redact(self, text: str) -> str:
        return _redact_secrets(text, self.secrets)

    def _cleanup_temp(self) -> None:
        with self.lock:
            path = self.temp_dir
            self.temp_dir = None
        if path:
            shutil.rmtree(path, ignore_errors=True)

    def cleanup_log(self) -> None:
        self._close_log()
        with self.lock:
            path = self.log_path
            self.log_path = None
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _log_line(self, tag: str, line: str) -> None:
        with self.lock:
            fh = self._log_file
            if fh is None or self._log_truncated:
                return
            entry = f"[{tag}] {line}\n"
            size = len(entry.encode("utf-8", errors="replace"))
            if self._log_bytes + size > MAX_JOB_LOG_BYTES:
                try:
                    fh.write("[meta] log size limit reached; further lines omitted\n")
                    fh.flush()
                except Exception:
                    pass
                self._log_truncated = True
                return
            try:
                fh.write(entry)
                fh.flush()
                self._log_bytes += size
            except Exception:
                pass

    def _close_log(self) -> None:
        with self.lock:
            fh = self._log_file
            self._log_file = None
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass

    def _append_assistant_text_locked(self, txt: str) -> None:
        if not txt or self._assistant_truncated:
            return
        safe_txt = self._redact(txt)
        remaining = MAX_ASSISTANT_TEXT_CHARS - self._assistant_chars
        if remaining <= 0:
            self._assistant_truncated = True
            return
        if len(safe_txt) > remaining:
            safe_txt = safe_txt[:remaining] + "\n...[output truncated]"
            self._assistant_truncated = True
        self.assistant_texts.append(safe_txt)
        self._assistant_chars += len(safe_txt)
        self.last_event = f"assistant_text(len={len(safe_txt)})"

    def _unregister_request(self) -> None:
        if self.request_id is None:
            return
        with JOBS_LOCK:
            if REQUEST_TO_JOB.get(self.request_id) == self.job_id:
                REQUEST_TO_JOB.pop(self.request_id, None)

    def _has_other_pgid_members(self, pgid: int, leader_pid: int) -> bool:
        if os.name == "nt":
            return False
        if not os.path.isdir("/proc"):
            # Non-Linux POSIX fallback: assume members may exist so caller cleans up.
            return True
        try:
            entries = os.listdir("/proc")
        except OSError:
            return True
        for name in entries:
            if not name.isdigit():
                continue
            pid = int(name)
            if pid == leader_pid:
                continue
            try:
                with open(f"/proc/{name}/stat", "r", encoding="ascii", errors="ignore") as fh:
                    stat = fh.read()
                rparen = stat.rfind(")")
                if rparen == -1:
                    continue
                fields = stat[rparen + 2 :].split()
                if len(fields) >= 3 and fields[0] != "Z" and int(fields[2]) == pgid:
                    return True
            except (OSError, ValueError):
                continue
        return False

    def _wait_leader_nowait(self, proc: subprocess.Popen[str], timeout_sec: float) -> bool:
        """Wait for leader exit without reaping on POSIX so its PGID stays pinned."""
        use_waitid = (
            os.name != "nt"
            and hasattr(os, "waitid")
            and hasattr(os, "P_PID")
            and hasattr(os, "WEXITED")
            and hasattr(os, "WNOWAIT")
            and hasattr(os, "WNOHANG")
        )
        if not use_waitid:
            try:
                proc.wait(timeout=timeout_sec)
                return False
            except subprocess.TimeoutExpired:
                return True

        deadline = time.monotonic() + timeout_sec
        delay = 0.01
        flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
        while True:
            try:
                res = os.waitid(os.P_PID, proc.pid, flags)
            except ChildProcessError:
                return False
            if res is not None:
                return False
            rem = deadline - time.monotonic()
            if rem <= 0:
                return True
            time.sleep(min(delay, rem))
            if delay < 0.05:
                delay = min(0.05, delay * 1.5)

    def _leader_exited_nowait(self, proc: subprocess.Popen[str]) -> bool:
        if (
            os.name != "nt"
            and hasattr(os, "waitid")
            and hasattr(os, "P_PID")
            and hasattr(os, "WEXITED")
            and hasattr(os, "WNOWAIT")
            and hasattr(os, "WNOHANG")
        ):
            try:
                return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
            except ChildProcessError:
                return True
        return proc.poll() is not None

    def _reap_pgid_members(self, pgid: int, leader_pid: int, grace_sec: float = 0.5) -> None:
        if os.name == "nt":
            return
        if self._has_other_pgid_members(pgid, leader_pid):
            try:
                os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            deadline = time.monotonic() + grace_sec
            has_procfs = os.path.isdir("/proc")
            while time.monotonic() < deadline:
                if has_procfs and not self._has_other_pgid_members(pgid, leader_pid):
                    break
                time.sleep(0.02)
        # Always send SIGKILL while the leader is pinned by WNOWAIT so a process-group
        # handoff (member A forks B then exits during /proc scan) cannot escape cleanup.
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def _kill_pgid_unlocked(self, proc: subprocess.Popen[str] | None, pgid: int | None, grace_sec: float) -> None:
        if os.name != "nt" and pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            if proc is not None and grace_sec > 0:
                deadline = time.monotonic() + grace_sec
                while time.monotonic() < deadline and not self._leader_exited_nowait(proc):
                    time.sleep(0.02)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            return
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
        except Exception:
            pass
        deadline = time.monotonic() + grace_sec
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def _kill_process_group(self, grace_sec: float = 1.5) -> None:
        with self._pgid_lock:
            with self.lock:
                proc = self.proc
                pgid = self._pgid
            if proc is None and pgid is None:
                return
            self._kill_pgid_unlocked(proc, pgid, grace_sec=grace_sec)

    def _write_stdin(self) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            return
        try:
            if self.stdin_payload is not None:
                proc.stdin.write(self.stdin_payload)
                proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    def start(self) -> None:
        log_path, log_file = _open_private_log(self.job_id)
        with self.lock:
            self.log_path = log_path
            self._log_file = log_file
            if self.cancel_requested:
                self.status = "cancelled"
                self.finished_at = time.time()
                early_cancelled = True
            else:
                early_cancelled = False
        if early_cancelled:
            self.cleanup_log()
            self._cleanup_temp()
            self._unregister_request()
            self.done_event.set()
            return

        stdin_mode = subprocess.PIPE if self.stdin_payload is not None else subprocess.DEVNULL
        try:
            proc = subprocess.Popen(
                self.cmd,
                env=self.env,
                cwd=self.cwd,
                stdin=stdin_mode,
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
                self.launch_error = self._redact(f"Error launching {self.backend} CLI: {exc}")
                self.finished_at = time.time()
            self.cleanup_log()
            self._cleanup_temp()
            self._unregister_request()
            self.done_event.set()
            return

        with self.lock:
            self.proc = proc
            self._pgid = proc.pid
            cancelled_during_spawn = self.cancel_requested
            self.status = "cancelling" if cancelled_during_spawn else "running"

        if cancelled_during_spawn:
            self._kill_process_group(grace_sec=0.2)

        try:
            if self.stdin_payload is not None:
                threading.Thread(target=self._write_stdin, daemon=True).start()
            t_out = threading.Thread(target=self._read_stdout, daemon=True)
            t_err = threading.Thread(target=self._read_stderr, daemon=True)
            t_wait = threading.Thread(target=self._wait_proc, args=(t_out, t_err), daemon=True)
            t_out.start()
            t_err.start()
            t_wait.start()
        except Exception as exc:
            with self._pgid_lock:
                with self.lock:
                    pgid = self._pgid
                self._kill_pgid_unlocked(proc, pgid, grace_sec=0.2)
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
                with self.lock:
                    self._pgid = None
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            with self.lock:
                self.status = "failed"
                self.launch_error = self._redact(f"Error starting job monitor threads: {exc}")
                self.finished_at = time.time()
            self.cleanup_log()
            self._cleanup_temp()
            self._unregister_request()
            self.done_event.set()

    def _safe_int(self, val: Any) -> int:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return 0
        try:
            return int(val)
        except Exception:
            return 0

    def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        total_bytes = 0
        capped = False
        try:
            for raw in proc.stdout:
                total_bytes += len(raw.encode("utf-8", errors="replace"))
                if total_bytes > MAX_JOB_STREAM_BYTES:
                    if not capped:
                        capped = True
                        self._log_line("meta", "stdout stream cap reached; draining remaining output")
                    continue
                line = raw.rstrip("\r\n")
                if not line:
                    continue
                safe_line = self._redact(line)
                self._log_line("out", safe_line)
                with self.lock:
                    self.stdout_tail.append(safe_line[:500])
                stripped = line.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    obj = json.loads(stripped)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                t = obj.get("type")
                with self.lock:
                    try:
                        if self.backend == "pi":
                            self._handle_pi_event_locked(obj, t)
                        else:
                            self._handle_claude_event_locked(obj, t)
                    except Exception:
                        self.last_event = "malformed_event"
        except Exception:
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    def _handle_claude_event_locked(self, obj: dict[str, Any], t: Any) -> None:
        if t == "system":
            self.last_event = f"system:{obj.get('subtype', 'init')}"
        elif t == "assistant":
            self.turns_seen += 1
            message = obj.get("message")
            blocks = message.get("content") if isinstance(message, dict) else None
            if isinstance(blocks, list):
                for blk in blocks:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text":
                        txt = blk.get("text")
                        if isinstance(txt, str) and txt:
                            self._append_assistant_text_locked(txt)
                    elif btype == "tool_use":
                        self.last_event = f"tool_use:{blk.get('name', 'unknown')}"
        elif t == "user":
            self.last_event = "tool_result"
        elif t == "result":
            self.final_result = obj
            self.last_event = f"result:{obj.get('subtype', 'done')}"

    def _handle_pi_event_locked(self, obj: dict[str, Any], t: Any) -> None:
        if t == "session":
            sid = obj.get("id")
            self.pi_session_id = sid if isinstance(sid, str) else None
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
            msg = obj.get("message")
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                return
            stop_reason = msg.get("stopReason")
            self.pi_last_stop_reason = stop_reason if isinstance(stop_reason, str) else None
            if msg.get("errorMessage"):
                self.pi_last_error = self._redact(str(msg.get("errorMessage")))
            usage = msg.get("usage")
            if isinstance(usage, dict):
                self.pi_usage["input_tokens"] += self._safe_int(usage.get("input"))
                self.pi_usage["output_tokens"] += self._safe_int(usage.get("output"))
                self.pi_usage["cache_read_input_tokens"] += self._safe_int(usage.get("cacheRead"))
                self.pi_usage["cache_creation_input_tokens"] += self._safe_int(usage.get("cacheWrite"))
                self.pi_usage["total_tokens"] += self._safe_int(usage.get("totalTokens"))
                cost = usage.get("cost")
                if isinstance(cost, dict) and isinstance(cost.get("total"), (int, float)) and not isinstance(cost.get("total"), bool):
                    self.pi_total_cost_usd += float(cost["total"])
            blocks = msg.get("content")
            if isinstance(blocks, list):
                for blk in blocks:
                    if isinstance(blk, dict) and blk.get("type") == "text":
                        txt = blk.get("text")
                        if isinstance(txt, str) and txt:
                            self._append_assistant_text_locked(txt)
        elif t == "agent_end":
            self.pi_agent_end_seen = True
            self.last_event = "agent_end"

    def _read_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        total_bytes = 0
        capped = False
        try:
            for raw in proc.stderr:
                total_bytes += len(raw.encode("utf-8", errors="replace"))
                if total_bytes > MAX_JOB_STREAM_BYTES:
                    if not capped:
                        capped = True
                        self._log_line("meta", "stderr stream cap reached; draining remaining output")
                    continue
                line = raw.rstrip("\r\n")
                if not line:
                    continue
                safe_line = self._redact(line)
                self._log_line("err", safe_line)
                with self.lock:
                    self.stderr_tail.append(safe_line[:500])
        except Exception:
            pass
        finally:
            try:
                proc.stderr.close()
            except Exception:
                pass

    def _wait_proc(self, t_out: threading.Thread, t_err: threading.Thread) -> None:
        proc = self.proc
        assert proc is not None
        try:
            timed_out = self._wait_leader_nowait(proc, self.timeout_sec)
            with self._pgid_lock:
                with self.lock:
                    pgid = self._pgid
                if os.name != "nt" and pgid is not None:
                    if timed_out:
                        self._kill_pgid_unlocked(proc, pgid, grace_sec=0.5)
                    else:
                        # Reap any surviving same-PGID grandchildren while the leader is still un-reaped.
                        self._reap_pgid_members(pgid, proc.pid, grace_sec=0.5)
                elif timed_out:
                    self._kill_pgid_unlocked(proc, None, grace_sec=0.5)
                rc = proc.wait()
                with self.lock:
                    self._pgid = None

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
                                "Empty assistant response with 0 tokens (upstream inline error or exhausted quota)."
                            )
                        self.status = "failed"
                elif self.final_result and not self.final_result.get("is_error", False):
                    self.status = "completed"
                else:
                    self.status = "failed"
        finally:
            self._close_log()
            self._cleanup_temp()
            self._unregister_request()
            self.done_event.set()

    def cancel(self, grace_sec: float = 1.5) -> None:
        with self.lock:
            if self.done_event.is_set():
                return
            self.cancel_requested = True
            self.last_event = "cancelling"
            has_proc = self.proc is not None or self._pgid is not None
        if has_proc:
            self._kill_process_group(grace_sec=grace_sec)

    def build_response(self) -> dict[str, Any]:
        with self.lock:
            elapsed_sec = round((self.finished_at or time.time()) - self.created_at, 2)
            stderr_list = list(self.stderr_tail)
            merged_text = "\n\n".join(self.assistant_texts).strip()
            fr = self.final_result

            if self.status in ("starting", "running", "cancelling"):
                payload = {
                    "ok": True,
                    "status": self.status,
                    "job_id": self.job_id,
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
                if not merged_text and isinstance(fr, dict) and fr.get("result") is not None:
                    merged_text = self._redact(str(fr.get("result") or "").strip())

                ok = self.status == "completed"
                raw_err = None
                if isinstance(fr, dict) and fr.get("is_error") and fr.get("result") is not None:
                    raw_err = self._redact(str(fr.get("result")))
                structured = {
                    "ok": ok,
                    "status": self.status,
                    "backend": self.backend,
                    "job_id": self.job_id,
                    "text": merged_text,
                    "num_turns": fr.get("num_turns") if isinstance(fr, dict) else self.turns_seen,
                    "duration_ms": fr.get("duration_ms") if isinstance(fr, dict) else int(elapsed_sec * 1000),
                    "total_cost_usd": fr.get("total_cost_usd") if isinstance(fr, dict) else None,
                    "usage": fr.get("usage") if isinstance(fr, dict) else None,
                    "session_id": fr.get("session_id") if isinstance(fr, dict) else None,
                    "is_error": not ok,
                    "raw_error": raw_err,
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
                if self.log_path:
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
                "backend": self.backend,
                "model": self.model,
                "effort": self.effort,
                "elapsed_sec": round((self.finished_at or time.time()) - self.created_at, 2),
                "turns_seen": self.turns_seen,
                "last_event": self.last_event,
            }


def _prune_old_jobs_locked() -> list[CellmateJob]:
    removed: list[CellmateJob] = []
    if len(JOBS) < MAX_RETAINED_JOBS:
        return removed
    finished = [(jid, j.finished_at or j.created_at) for jid, j in JOBS.items() if j.done_event.is_set()]
    finished.sort(key=lambda item: item[1])
    while len(JOBS) >= MAX_RETAINED_JOBS and finished:
        jid, _ = finished.pop(0)
        job = JOBS.pop(jid, None)
        if job is not None:
            removed.append(job)
    return removed


def _shutdown_all_jobs() -> None:
    global _SHUTTING_DOWN
    with JOBS_LOCK:
        _SHUTTING_DOWN = True
        all_jobs = list(JOBS.values())
    for job in all_jobs:
        if not job.done_event.is_set():
            job.cancel(grace_sec=0.5)
    deadline = time.time() + 3.0
    for job in all_jobs:
        rem = max(0.0, deadline - time.time())
        if not job.done_event.is_set():
            job.done_event.wait(timeout=rem)
            if not job.done_event.is_set():
                job._kill_process_group(grace_sec=0.2)
        job.cleanup_log()
        job._cleanup_temp()
    _remove_log_dir()


def _parse_bounded_int(args: dict[str, Any], key: str, default: int, min_v: int, max_v: int) -> tuple[int, str | None]:
    if key not in args:
        return default, None
    val = args[key]
    if isinstance(val, bool) or not isinstance(val, int):
        return 0, f"Error: {key} must be an integer between {min_v} and {max_v}."
    if val < min_v or val > max_v:
        return 0, f"Error: {key} must be between {min_v} and {max_v}."
    return val, None


def _parse_tools_arg(
    args: dict[str, Any],
    key: str,
    default_csv: str,
    backend: str,
    restrict_to: set[str] | None = None,
) -> tuple[list[str], str | None]:
    if key not in args:
        raw: Any = default_csv
    else:
        raw = args[key]
        if not isinstance(raw, str):
            return [], f"Error: {key} must be a string (use '' to disable tools)."

    if not raw.strip():
        return [], None

    table = PI_TOOL_ALIASES if backend == "pi" else CLAUDE_TOOL_ALIASES
    out: list[str] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok.startswith("-"):
            return [], f"Error: invalid tool name {tok!r} in {key}."
        mapped = table.get(tok.lower())
        if mapped is None:
            allowed = ", ".join(sorted(set(table.values())))
            return [], f"Error: unsupported tool {tok!r} in {key} (allowed for {backend}: {allowed})."
        if restrict_to is not None and mapped not in restrict_to:
            return [], f"Error: {key} item {mapped!r} is not enabled by tools."
        if mapped not in out:
            out.append(mapped)
    return out, None


def _validate_model_id(raw_model: Any, default_model: str) -> tuple[str | None, str | None]:
    if raw_model is not None and not isinstance(raw_model, str):
        return None, "Error: model must be a string."
    candidate = raw_model.strip() if isinstance(raw_model, str) else ""
    if not candidate:
        candidate = default_model.strip()
    if not candidate:
        return None, (
            "Error: no model specified. Pass 'model' in cellmate_ask or set Default Model "
            "in plugin settings (call cellmate_models to inspect available IDs)."
        )
    if ".." in candidate or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", candidate):
        return None, f"Error: invalid model name {candidate!r}."
    return candidate, None


def _build_pi_command(
    base_cmd: list[str],
    model: str,
    effort: str,
    mapped_tools: list[str],
    prompt: str,
    provider: str = "cellmate",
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
    cmd += ["--", safe_prompt]
    return cmd


def _handle_ask(args: dict[str, Any], request_id: Any = None) -> dict[str, Any]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return {"content": [{"type": "text", "text": "Error: prompt must be a non-empty string."}], "isError": True}

    cfg, cfg_err = _resolve_runtime_config()
    if cfg.mode == "unconfigured" or cfg_err:
        return {
            "content": [{"type": "text", "text": f"Configuration required: {cfg_err}"}],
            "isError": True,
        }

    if "backend" not in args:
        backend = _default_backend()
    elif isinstance(args["backend"], str) and args["backend"].strip().lower() in ALLOWED_BACKENDS:
        backend = args["backend"].strip().lower()
    else:
        return {"content": [{"type": "text", "text": "Error: backend must be 'pi' or 'claude'."}], "isError": True}

    model, model_err = _validate_model_id(args.get("model"), cfg.default_model)
    if model_err or not model:
        return {"content": [{"type": "text", "text": model_err or "Invalid model."}], "isError": True}

    if "effort" not in args:
        effort = _default_effort()
    elif isinstance(args["effort"], str) and args["effort"].strip().lower() in ALLOWED_EFFORTS:
        effort = args["effort"].strip().lower()
    else:
        return {
            "content": [{"type": "text", "text": f"Error: effort must be one of {', '.join(ALLOWED_EFFORTS)}."}],
            "isError": True,
        }

    permission_mode: str | None = None
    if "permission_mode" in args:
        pm = args["permission_mode"]
        if not isinstance(pm, str) or pm not in ALLOWED_PERMISSION_MODES:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Error: permission_mode must be one of {', '.join(ALLOWED_PERMISSION_MODES)}.",
                    }
                ],
                "isError": True,
            }
        permission_mode = pm

    default_tools = DEFAULT_PI_TOOLS if backend == "pi" else DEFAULT_CLAUDE_TOOLS
    mapped_tools, tools_err = _parse_tools_arg(args, "tools", default_tools, backend)
    if tools_err:
        return {"content": [{"type": "text", "text": tools_err}], "isError": True}

    allowed_list: list[str] = []
    if backend == "claude":
        if mapped_tools:
            default_allowed = ",".join(mapped_tools)
            allowed_list, allowed_err = _parse_tools_arg(
                args, "allowed_tools", default_allowed, backend, restrict_to=set(mapped_tools)
            )
            if allowed_err:
                return {"content": [{"type": "text", "text": allowed_err}], "isError": True}
        elif "allowed_tools" in args:
            allowed_list, allowed_err = _parse_tools_arg(args, "allowed_tools", "", backend, restrict_to=set())
            if allowed_err:
                return {"content": [{"type": "text", "text": allowed_err}], "isError": True}

    cwd: str | None = None
    if "workdir" in args:
        raw_wd = args["workdir"]
        if not isinstance(raw_wd, str) or not raw_wd.strip():
            return {"content": [{"type": "text", "text": "Error: workdir must be a non-empty directory path."}], "isError": True}
        wd = raw_wd.strip()
        if not os.path.isdir(wd):
            return {"content": [{"type": "text", "text": f"Error: workdir does not exist or is not a directory: {wd}"}], "isError": True}
        cwd = wd

    timeout_sec, timeout_err = _parse_bounded_int(args, "timeout_sec", DEFAULT_JOB_TIMEOUT_SEC, 10, MAX_JOB_TIMEOUT_SEC)
    if timeout_err:
        return {"content": [{"type": "text", "text": timeout_err}], "isError": True}
    wait_sec, wait_err = _parse_bounded_int(args, "wait_sec", DEFAULT_MCP_WAIT_SEC, 0, MAX_MCP_WAIT_SEC)
    if wait_err:
        return {"content": [{"type": "text", "text": wait_err}], "isError": True}

    env = _build_minimal_env()
    temp_dir: str | None = None
    registered = False
    stdin_payload: str | None = None
    secrets_list: list[str] = [cfg.api_key] if cfg.api_key else []
    if cfg.mode == "local_gateway":
        gw_tok = _read_local_gateway_token()
        if gw_tok:
            secrets_list.append(gw_tok)
    secrets = tuple(secrets_list)

    try:
        if backend == "pi":
            if cfg.mode == "local_gateway":
                # Fail closed: never silently switch upstream when local wrapper is missing.
                if not _is_executable_file(_LOCAL_CCR_PI_BIN):
                    return {"content": [{"type": "text", "text": "Error: local gateway pi wrapper is missing or not executable."}], "isError": True}
                gw_model = model[len("openai/") :] if model.startswith("openai/") else model
                env["PI_OFFLINE"] = "1"
                env["PI_TELEMETRY"] = "0"
                cmd = _build_pi_command([_LOCAL_CCR_PI_BIN], gw_model, effort, mapped_tools, prompt, provider="ccr")
            else:
                pi_base, pi_label = _find_pi_command()
                if not pi_base:
                    return {
                        "content": [{"type": "text", "text": f"Error: pi runtime unavailable ({pi_label})."}],
                        "isError": True,
                    }
                temp_dir = _prepare_pi_direct_dir(cfg, model, effort)
                env["PI_CODING_AGENT_DIR"] = temp_dir
                env["PI_OFFLINE"] = "1"
                env["PI_TELEMETRY"] = "0"
                env["CELLMATE_RUNTIME_KEY"] = cfg.api_key or "cellmate-no-auth"
                cmd = _build_pi_command(pi_base, model, effort, mapped_tools, prompt)
        else:
            if cfg.mode == "local_gateway":
                # Fail closed: never fall back to host claude CLI when local gateway wrapper is missing.
                if not _is_executable_file(_LOCAL_CCR_CLAUDE_BIN):
                    return {"content": [{"type": "text", "text": "Error: local gateway claude wrapper is missing or not executable."}], "isError": True}
                gw_model = model[len("openai/") :] if model.startswith("openai/") else model
                claude_effort = "low" if effort in ("off", "minimal") else effort
                env["CLAUDE_GPT_MODEL"] = f"openai/{gw_model}"
                stdin_payload = prompt
                cmd = [
                    _LOCAL_CCR_CLAUDE_BIN,
                    "-p",
                    "--effort",
                    claude_effort,
                    "--autocompact",
                    "256k",
                    "--exclude-dynamic-system-prompt-sections",
                    "--setting-sources",
                    "",
                    "--no-session-persistence",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                    "--output-format",
                    "stream-json",
                    "--verbose",
                    "--tools",
                    ",".join(mapped_tools) if mapped_tools else "",
                ]
                if permission_mode:
                    cmd += ["--permission-mode", permission_mode]
                if allowed_list:
                    cmd += ["--allowedTools", ",".join(allowed_list)]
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
                if not cfg.api_key and not _is_loopback_url(cfg.base_url):
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "Error: backend='claude' requires an API Key for non-loopback endpoints "
                                    "(refusing to fall back to host account credentials)."
                                ),
                            }
                        ],
                        "isError": True,
                    }
                claude_bin, claude_err = _find_claude_binary()
                if not claude_bin:
                    return {"content": [{"type": "text", "text": claude_err or "Error: claude CLI was not found."}], "isError": True}
                temp_dir = tempfile.mkdtemp(prefix="cellmate-claude-")
                if os.name != "nt":
                    os.chmod(temp_dir, 0o700)
                claude_effort = "low" if effort in ("off", "minimal") else effort
                env["CLAUDE_CONFIG_DIR"] = temp_dir
                env["XDG_CONFIG_HOME"] = temp_dir
                env["ANTHROPIC_BASE_URL"] = cfg.base_url
                env["ANTHROPIC_API_KEY"] = cfg.api_key or "cellmate-no-auth"
                env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
                stdin_payload = prompt
                cmd = [
                    claude_bin,
                    "--model",
                    model,
                    "-p",
                    "--effort",
                    claude_effort,
                    "--autocompact",
                    "256k",
                    "--exclude-dynamic-system-prompt-sections",
                    "--setting-sources",
                    "",
                    "--no-session-persistence",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                    "--output-format",
                    "stream-json",
                    "--verbose",
                    "--tools",
                    ",".join(mapped_tools) if mapped_tools else "",
                ]
                if permission_mode:
                    cmd += ["--permission-mode", permission_mode]
                if allowed_list:
                    cmd += ["--allowedTools", ",".join(allowed_list)]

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
            temp_dir=temp_dir,
            stdin_payload=stdin_payload,
            secrets=secrets,
            request_id=request_id,
        )
        pruned: list[CellmateJob] = []
        with JOBS_LOCK:
            if _SHUTTING_DOWN:
                return {"content": [{"type": "text", "text": "Error: server is shutting down."}], "isError": True}
            active_count = sum(1 for j in JOBS.values() if not j.done_event.is_set())
            if active_count >= MAX_CONCURRENT_JOBS:
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Error: maximum concurrent jobs limit ({MAX_CONCURRENT_JOBS}) reached.",
                        }
                    ],
                    "isError": True,
                }
            pruned = _prune_old_jobs_locked()
            JOBS[job_id] = job
            if request_id is not None:
                REQUEST_TO_JOB[request_id] = job_id
            registered = True
    finally:
        if not registered and temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)

    for old_job in pruned:
        old_job.cleanup_log()

    job.start()
    if wait_sec > 0:
        job.done_event.wait(timeout=wait_sec)
    job._unregister_request()
    return job.build_response()


def _handle_job_status(args: dict[str, Any]) -> dict[str, Any]:
    if "job_id" not in args or args.get("job_id") == "":
        with JOBS_LOCK:
            items = [j.summary() for j in JOBS.values()]
        items.sort(key=lambda x: x["elapsed_sec"])
        return {
            "content": [{"type": "text", "text": json.dumps({"jobs": items}, ensure_ascii=False, indent=2)}],
            "structuredContent": {"jobs": items},
            "isError": False,
        }

    job_id = args["job_id"]
    if not isinstance(job_id, str):
        return {"content": [{"type": "text", "text": "Error: job_id must be a string."}], "isError": True}

    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        return {"content": [{"type": "text", "text": f"Error: unknown job_id {job_id}"}], "isError": True}

    wait_sec, wait_err = _parse_bounded_int(args, "wait_sec", DEFAULT_MCP_WAIT_SEC, 0, MAX_MCP_WAIT_SEC)
    if wait_err:
        return {"content": [{"type": "text", "text": wait_err}], "isError": True}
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
    claude_bin, claude_err = _find_claude_binary()
    claude_runtime = claude_bin or (claude_err or "missing")

    with JOBS_LOCK:
        active_jobs = [j.summary() for j in JOBS.values() if not j.done_event.is_set()]

    if cfg.mode == "local_gateway":
        svc = ""
        try:
            svc = subprocess.run(
                ["systemctl", "is-active", _LOCAL_CCR_SERVICE],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
        except Exception:
            svc = "unknown"
        gw_tok = _read_local_gateway_token()
        gw_secrets = (gw_tok,) if gw_tok else ()
        health: Any = None
        models: list[str] = []
        try:
            origin_h = _origin_of(_LOCAL_CCR_HEALTH_URL)
            if origin_h is None:
                raise ValueError("Invalid local health URL")
            opener_h = urllib.request.build_opener(_SameOriginRedirectHandler(origin_h))
            with opener_h.open(_LOCAL_CCR_HEALTH_URL, timeout=5) as r:
                raw_h = r.read(MAX_MODELS_RESPONSE_BYTES + 1)
                if len(raw_h) > MAX_MODELS_RESPONSE_BYTES:
                    raise ValueError("Health response too large")
                health = json.loads(raw_h.decode("utf-8", errors="replace"))
            req = urllib.request.Request(_LOCAL_CCR_MODELS_URL, headers={"Authorization": f"Bearer {gw_tok}"})
            with opener_h.open(req, timeout=5) as r:
                raw_m = r.read(MAX_MODELS_RESPONSE_BYTES + 1)
                if len(raw_m) > MAX_MODELS_RESPONSE_BYTES:
                    raise ValueError("Models response too large")
                models = _parse_models_payload(json.loads(raw_m.decode("utf-8", errors="replace")))
        except Exception as exc:
            health = {"error": _redact_secrets(str(exc), gw_secrets)}

        gw_claude = _LOCAL_CCR_CLAUDE_BIN if _is_executable_file(_LOCAL_CCR_CLAUDE_BIN) else "missing"
        data = {
            "ok": svc == "active",
            "version": VERSION,
            "mode": "local_gateway",
            "gateway_service_active": svc == "active",
            "health": health,
            "default_model": cfg.default_model,
            "default_effort": _default_effort(),
            "default_backend": _default_backend(),
            "pi_runtime": pi_runtime,
            "claude_runtime": gw_claude,
            "models": models,
            "active_jobs": active_jobs,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
            "structuredContent": data,
            "isError": svc != "active",
        }

    if cfg.mode == "direct":
        live_models, probe_err = _fetch_direct_models(cfg)
        combined = list(cfg.custom_models)
        for mid in live_models:
            if mid not in combined:
                combined.append(mid)
        ok = (probe_err is None) or bool(combined)
        data = {
            "ok": ok,
            "version": VERSION,
            "mode": "direct",
            "protocol": cfg.protocol,
            "base_url": _redact_url(cfg.base_url),
            "api_key_configured": bool(cfg.api_key),
            "default_model": cfg.default_model,
            "default_effort": _default_effort(),
            "default_backend": _default_backend(),
            "pi_runtime": pi_runtime,
            "claude_runtime": claude_runtime,
            "models": combined,
            "probe_error": _redact_secrets(probe_err or "", (cfg.api_key,)) or None,
            "active_jobs": active_jobs,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
            "structuredContent": data,
            "isError": not ok,
        }

    data = {
        "ok": False,
        "version": VERSION,
        "mode": "unconfigured",
        "error": _redact_secrets(cfg_err or "Plugin settings are not configured yet.", (cfg.api_key,)),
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

    query = ""
    if "query" in args:
        if not isinstance(args["query"], str):
            return {"content": [{"type": "text", "text": "Error: query must be a string."}], "isError": True}
        query = args["query"].strip().lower()

    if cfg.mode == "local_gateway":
        family = args.get("family", "all")
        if not isinstance(family, str) or family not in ("all", "gpt6"):
            return {"content": [{"type": "text", "text": "Error: family must be 'all' or 'gpt6'."}], "isError": True}
        raw_sync = args.get("sync_gateway", False)
        if not isinstance(raw_sync, bool):
            return {"content": [{"type": "text", "text": "Error: sync_gateway must be a boolean."}], "isError": True}
        with JOBS_LOCK:
            active_count = sum(1 for j in JOBS.values() if not j.done_event.is_set())
        deferred_active = raw_sync and active_count > 0
        cmd = ["sudo", "-n", _LOCAL_CCR_MODELS_BIN, "--family", family]
        if raw_sync and not deferred_active:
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
            return {"content": [{"type": "text", "text": _redact_secrets(f"Failed to query upstream models: {exc}")}], "isError": True}
        out = proc.stdout.strip()
        try:
            payload = json.loads(out)
        except Exception:
            detail = _redact_secrets(proc.stderr.strip() or out or f"exit code {proc.returncode}")
            return {"content": [{"type": "text", "text": f"Failed to parse model list: {detail}"}], "isError": True}
        if not isinstance(payload, dict):
            return {"content": [{"type": "text", "text": "Failed to parse model list: unexpected non-object JSON."}], "isError": True}
        if deferred_active:
            payload["sync_deferred_active_jobs"] = active_count
        if query:
            for list_key in ("gpt6_models", "other_text_models", "ccr_models", "models"):
                if isinstance(payload.get(list_key), list):
                    payload[list_key] = [m for m in payload[list_key] if isinstance(m, str) and query in m.lower()]
        is_err = proc.returncode != 0 or not payload.get("ok")
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "structuredContent": payload,
            "isError": is_err,
        }

    discovered, fetch_err = _fetch_direct_models(cfg)
    merged = list(cfg.custom_models)
    for mid in discovered:
        if mid not in merged:
            merged.append(mid)
    if query:
        merged = [m for m in merged if query in m.lower()]

    ok = (fetch_err is None) or bool(merged)
    payload = {
        "ok": ok,
        "version": VERSION,
        "mode": "direct",
        "protocol": cfg.protocol,
        "base_url": _redact_url(cfg.base_url),
        "query": query or None,
        "count": len(merged),
        "models": merged,
        "custom_models": cfg.custom_models,
        "upstream_error": _redact_secrets(fetch_err or "", (cfg.api_key,)) or None,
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


def _valid_rpc_id(val: Any) -> bool:
    return val is None or isinstance(val, str) or (isinstance(val, int) and not isinstance(val, bool))


def _dispatch_message(msg: Any) -> None:
    is_notification = False
    msg_id: Any = None
    try:
        if not isinstance(msg, dict):
            _write({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            return

        is_notification = "id" not in msg
        if not is_notification:
            msg_id = msg["id"]
            if not _valid_rpc_id(msg_id):
                _write({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request id"}})
                return

        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if not is_notification:
                _write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32600, "message": "Invalid Request method"}})
            return

        raw_params = msg.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            if not is_notification:
                _write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Invalid params"}})
            return

        if method == "notifications/initialized":
            return
        if method == "notifications/cancelled":
            req_id = params.get("requestId")
            if _valid_rpc_id(req_id) and req_id is not None:
                with JOBS_LOCK:
                    target_jid = REQUEST_TO_JOB.get(req_id)
                    target_job = JOBS.get(target_jid) if target_jid else None
                if target_job is not None:
                    target_job.cancel()
            return
        if is_notification:
            return

        if method == "initialize":
            req_ver = params.get("protocolVersion")
            ver = req_ver if isinstance(req_ver, str) and req_ver in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
            _write(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": ver,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "cellmate", "version": VERSION},
                    },
                }
            )
            return
        if method == "ping":
            _write({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return
        if method == "tools/list":
            _write({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}})
            return
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                _write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Tool name must be a string"}})
                return
            raw_args = params.get("arguments")
            if raw_args is None:
                args: dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                res = {"content": [{"type": "text", "text": "Error: arguments must be a JSON object."}], "isError": True}
                _write({"jsonrpc": "2.0", "id": msg_id, "result": res})
                return

            if name == "cellmate_ask":
                res = _handle_ask(args, request_id=msg_id)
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

        _write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    except Exception as exc:
        if not is_notification:
            safe_msg = _redact_secrets(str(exc), (os.environ.get("CELLMATE_API_KEY", ""),))
            _write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": f"Internal error: {safe_msg}"}})


def main() -> int:
    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        if stop_event.is_set():
            return
        stop_event.set()
        raise SystemExit(0)

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                pass

    try:
        for line in sys.stdin:
            if stop_event.is_set():
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                _write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            threading.Thread(target=_dispatch_message, args=(msg,), daemon=True).start()
    finally:
        stop_event.set()
        _shutdown_all_jobs()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Stdio MCP server exposing local pi-gpt (default) / claude-gpt CLIs via CCR + OpenAI."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from collections import deque
from typing import Any

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_BACKEND = "pi"
ALLOWED_BACKENDS = ("pi", "claude")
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

JOB_LOG_DIR = "/tmp/gpt-relay-jobs"
MAX_MCP_WAIT_SEC = 50
DEFAULT_MCP_WAIT_SEC = 45
MAX_JOB_TIMEOUT_SEC = 1800
DEFAULT_JOB_TIMEOUT_SEC = 600
MAX_RETAINED_JOBS = 64

WRITE_LOCK = threading.Lock()
JOBS_LOCK = threading.Lock()
JOBS: dict[str, "GptJob"] = {}

TOOLS = [
    {
        "name": "ask_gpt_cli",
        "description": (
            "Delegate a prompt or workspace task to the local unlogged pi-gpt CLI (default, minimal prompt) "
            "or claude-gpt CLI, routed via local CCR gateway to OpenAI Responses API. "
            "Supports any model available in gpt_list_models (defaults to gpt-6.2-sol) and configurable reasoning effort. "
            "Waits up to wait_sec (default 45s, max 50s to avoid client MCP 60s timeout); "
            "if still running, returns status='running' with a job_id for gpt_job_status."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["prompt"],
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The prompt or task instruction for the worker CLI.",
                },
                "model": {
                    "type": "string",
                    "default": DEFAULT_MODEL,
                    "description": "Target OpenAI model ID (default gpt-6.2-sol; call gpt_list_models to fetch/sync live models).",
                },
                "effort": {
                    "type": "string",
                    "enum": list(ALLOWED_EFFORTS),
                    "default": "high",
                    "description": "Reasoning effort / thinking level (default high; pi supports off/minimal/low/medium/high/xhigh).",
                },
                "backend": {
                    "type": "string",
                    "enum": list(ALLOWED_BACKENDS),
                    "default": DEFAULT_BACKEND,
                    "description": "CLI backend: 'pi' (default, lightweight coding agent) or 'claude' (legacy claude-gpt).",
                },
                "tools": {
                    "type": "string",
                    "default": "read,grep,find,ls",
                    "description": "Comma-separated tools to enable (pi: read,grep,find,ls,bash,edit,write; empty string disables tools).",
                },
                "allowed_tools": {
                    "type": "string",
                    "default": "Read,Grep,Glob",
                    "description": "Optional pre-allowed tools (used only when backend='claude').",
                },
                "permission_mode": {
                    "type": "string",
                    "enum": list(ALLOWED_PERMISSION_MODES),
                    "description": "Optional --permission-mode (used only when backend='claude').",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional working directory path inside the environment.",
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
                        "(0-50, default 45 so the MCP call stays under 60s client timeout)."
                    ),
                },
            },
        },
    },
    {
        "name": "gpt_job_status",
        "description": (
            "Check or long-poll a background ask_gpt_cli job by job_id (waits up to wait_sec, "
            "default 45s, until completion). Omit job_id to list recent/active jobs."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Job ID returned by ask_gpt_cli when status='running'. Omit to list jobs.",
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
        "name": "gpt_job_cancel",
        "description": "Terminate a running background ask_gpt_cli job and its child processes.",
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
        "name": "gpt_gateway_status",
        "description": "Check local CCR gateway health, systemd service status, and registered models.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    },
    {
        "name": "gpt_list_models",
        "description": (
            "Fetch live available models from OpenAI upstream (/v1/models) and optionally sync "
            "newly discovered models into local CCR so ask_gpt_cli can use them immediately without manual edits."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "family": {
                    "type": "string",
                    "enum": ["gpt6", "all"],
                    "default": "gpt6",
                    "description": "Filter/sync only GPT-6 series ('gpt6') or all live text/reasoning models ('all').",
                },
                "sync_gateway": {
                    "type": "boolean",
                    "default": True,
                    "description": "When true, automatically register new upstream models into local CCR.",
                },
            },
        },
    },
]


class GptJob:
    """Tracks one background pi-gpt or claude-gpt invocation with live JSONL and stderr capture."""

    def __init__(
        self,
        job_id: str,
        cmd: list[str],
        env: dict[str, str],
        cwd: str | None,
        model: str,
        effort: str,
        timeout_sec: int,
        backend: str = DEFAULT_BACKEND,
    ) -> None:
        self.job_id = job_id
        self.cmd = cmd
        self.env = env
        self.cwd = cwd
        self.model = model
        self.effort = effort
        self.timeout_sec = timeout_sec
        self.backend = backend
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
                self.launch_error = f"Error launching claude-gpt: {exc}"
                self.finished_at = time.time()
            self._close_log()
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
                    "model_requested": self.model,
                    "effort_requested": self.effort,
                    "elapsed_sec": elapsed_sec,
                    "turns_seen": self.turns_seen,
                    "last_event": self.last_event,
                    "partial_text_preview": merged_text[-1000:] if merged_text else "",
                    "stderr_tail": stderr_list[-10:],
                    "log_path": self.log_path,
                    "next_action": "Call gpt_job_status with this job_id to continue waiting.",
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
                if not merged_text and fr:
                    merged_text = str(fr.get("result") or "").strip()

                ok = self.status == "completed"
                structured = {
                    "ok": ok,
                    "status": self.status,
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
                cli_label = "pi-gpt" if self.backend == "pi" else "claude-gpt"
                err_parts: list[str] = [f"{cli_label} {self.status} (job_id={self.job_id}, exit_code={self.exit_code}, elapsed={elapsed_sec}s)"]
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
                "model": self.model,
                "effort": self.effort,
                "elapsed_sec": round((self.finished_at or time.time()) - self.created_at, 2),
                "turns_seen": self.turns_seen,
                "last_event": self.last_event,
                "exit_code": self.exit_code,
                "log_path": self.log_path,
            }


def _prune_old_jobs_locked() -> None:
    if len(JOBS) <= MAX_RETAINED_JOBS:
        return
    finished = [
        (j.finished_at or j.created_at, jid)
        for jid, j in JOBS.items()
        if j.done_event.is_set()
    ]
    finished.sort()
    for _, jid in finished[: max(0, len(JOBS) - MAX_RETAINED_JOBS)]:
        JOBS.pop(jid, None)


def _clamp_int(val: Any, default: int, min_v: int, max_v: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        return default
    if val < min_v:
        return min_v
    if val > max_v:
        return max_v
    return val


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


def _handle_ask_gpt_cli(args: dict[str, Any]) -> dict[str, Any]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return {"content": [{"type": "text", "text": "Error: prompt must be a non-empty string."}], "isError": True}

    backend = args.get("backend") or DEFAULT_BACKEND
    if backend not in ALLOWED_BACKENDS:
        return {"content": [{"type": "text", "text": f"Error: unsupported backend {backend}"}], "isError": True}

    raw_model = args.get("model") or DEFAULT_MODEL
    if not isinstance(raw_model, str) or not raw_model.strip():
        return {"content": [{"type": "text", "text": "Error: model must be a non-empty string."}], "isError": True}
    model = raw_model.strip()
    if model.startswith("openai/"):
        model = model[len("openai/"):]
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", model):
        return {"content": [{"type": "text", "text": f"Error: invalid model name {raw_model}"}], "isError": True}

    effort = args.get("effort") or "high"
    if effort not in ALLOWED_EFFORTS:
        return {"content": [{"type": "text", "text": f"Error: unsupported effort {effort}"}], "isError": True}

    permission_mode = args.get("permission_mode")
    if permission_mode is not None and permission_mode not in ALLOWED_PERMISSION_MODES:
        return {"content": [{"type": "text", "text": f"Error: unsupported permission_mode {permission_mode}"}], "isError": True}

    default_tools = "read,grep,find,ls" if backend == "pi" else "Read,Grep,Glob"
    raw_tools = args.get("tools", default_tools)
    mapped_tools = _map_tools(raw_tools, backend)
    allowed_tools = args.get("allowed_tools", "Read,Grep,Glob")
    workdir = args.get("workdir")
    timeout_sec = _clamp_int(args.get("timeout_sec"), DEFAULT_JOB_TIMEOUT_SEC, 10, MAX_JOB_TIMEOUT_SEC)
    wait_sec = _clamp_int(args.get("wait_sec"), DEFAULT_MCP_WAIT_SEC, 0, MAX_MCP_WAIT_SEC)

    env = os.environ.copy()

    if backend == "pi":
        pi_thinking = "xhigh" if effort == "max" else effort
        cmd = [
            "/usr/local/bin/pi-gpt",
            "--provider", "ccr",
            "--model", model,
            "--thinking", pi_thinking,
            "--mode", "json",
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
    else:
        claude_effort = "low" if effort in ("off", "minimal") else effort
        env["CLAUDE_GPT_MODEL"] = f"openai/{model}"
        cmd = [
            "/usr/local/bin/claude-gpt",
            "-p", prompt,
            "--effort", claude_effort,
            "--autocompact", "256k",
            "--exclude-dynamic-system-prompt-sections",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}',
            "--output-format", "stream-json",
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
    job = GptJob(job_id, cmd, env, cwd, model, effort, timeout_sec, backend=backend)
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


def _handle_status() -> dict[str, Any]:
    svc = subprocess.run(
        ["systemctl", "is-active", "cage-ccr-openai.service"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    health: Any = None
    models: list[str] = []
    try:
        with urllib.request.urlopen("http://127.0.0.1:3456/health", timeout=5) as r:
            health = json.loads(r.read().decode("utf-8"))
        tok = open("/etc/cage-ccr/client.token", "r", encoding="utf-8").read().strip()
        req = urllib.request.Request(
            "http://127.0.0.1:3456/v1/models",
            headers={"Authorization": "Bearer " + tok},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            models = [m.get("id") for m in json.loads(r.read().decode("utf-8")).get("data", []) if m.get("id")]
    except Exception as exc:
        health = {"error": str(exc)}

    with JOBS_LOCK:
        active_jobs = [j.summary() for j in JOBS.values() if not j.done_event.is_set()]

    data = {"service": svc, "health": health, "models": models, "active_jobs": active_jobs}
    return {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
        "structuredContent": data,
        "isError": svc != "active",
    }


def _handle_list_models(args: dict[str, Any]) -> dict[str, Any]:
    family = args.get("family") or "gpt6"
    if family not in ("gpt6", "all"):
        return {"content": [{"type": "text", "text": f"Error: invalid family {family}"}], "isError": True}
    sync_gateway = bool(args.get("sync_gateway", True))
    with JOBS_LOCK:
        active_count = sum(1 for j in JOBS.values() if not j.done_event.is_set())
    deferred_active = sync_gateway and active_count > 0

    cmd = ["sudo", "-n", "/usr/local/sbin/ccr-openai-models", "--family", family]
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

    if proc.returncode != 0 or not payload.get("ok"):
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "structuredContent": payload,
            "isError": True,
        }
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "structuredContent": payload,
        "isError": False,
    }


def _write(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with WRITE_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _dispatch_message(msg: dict[str, Any]) -> None:
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        req_ver = (msg.get("params") or {}).get("protocolVersion", SUPPORTED_VERSIONS[0])
        ver = req_ver if req_ver in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        _write({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": ver,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "gpt-relay", "version": "0.3.0"},
            },
        })
    elif method == "ping":
        _write({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "tools/list":
        _write({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "ask_gpt_cli":
                res = _handle_ask_gpt_cli(args)
            elif name == "gpt_job_status":
                res = _handle_job_status(args)
            elif name == "gpt_job_cancel":
                res = _handle_job_cancel(args)
            elif name == "gpt_gateway_status":
                res = _handle_status()
            elif name == "gpt_list_models":
                res = _handle_list_models(args)
            else:
                _write({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown tool: {name}"}})
                return
            _write({"jsonrpc": "2.0", "id": req_id, "result": res})
        except Exception as exc:
            _write({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Internal error in {name}: {exc}"}], "isError": True},
            })
    else:
        _write({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if "id" not in msg:
            continue
        method = msg.get("method")
        if method == "tools/call":
            threading.Thread(target=_dispatch_message, args=(msg,), daemon=True).start()
        else:
            _dispatch_message(msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

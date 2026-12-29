# Claude Cage Cellmate（狱友）

一个为 **[Claude Cage](https://github.com/Lee-xeo/Claude-Cage)** 开发的 Guest MCP 插件（插件市场 ID：`cellmate`，显示名：**狱友 / Cellmate**），运行在环境内（`kind: "guest"`），让 Claude Code / Claude Desktop 可以按需摇来外部或本地大模型充当「狱友」，协同完成代码审查、第二意见、并行推理或长上下文分析任务。

> **开发初衷与适用场景**：
> - 最初用于**消耗 GPT Pro 订阅每月赠送的 OpenAI API Key 额度**，避免额外赠送额度白白过期；
> - 现已升级为**双模通用调度器**：支持 OpenAI（Responses / Chat Completions）、**Anthropic、Google Gemini、DeepSeek、OpenRouter、本地 Ollama/vLLM/LM Studio 或任意兼容端点**；
> - 默认采用极简提示词的 [`@mariozechner/pi-coding-agent@0.73.1`](https://github.com/badlogic/pi-mono)（MIT）作为底层 CLI 后端，显著降低每轮系统提示词和缓存 Token 消耗。
> - **与市场版的关系**：提交至 `Lee-xeo/cage-plugins` 市场的发布版（`v0.4.5`）仅保留纯标准插件设置直连模式、移除私人系统路径且默认模型留空；本仓库在此基础上额外附带可选的 `vm/` 隔离 CCR 网关模板与 `local_gateway` 兼容逻辑（均已同步 `v0.4.5` 全部安全与并发加固）。

## 暴露的 MCP 工具

| 工具 | 用途 |
| --- | --- |
| `cellmate_ask` | 委派问题或工作区任务给 CLI 后端（默认 `backend: "pi"`、默认只读工具 `read,grep,find,ls`，可显式传 `""` 禁用或按严格白名单启用 `bash,edit,write`）。同步等待 `wait_sec`（默认 `45s`，上限 `50s`），超时自动转入后台并返回 `job_id`。 |
| `cellmate_status` | 按 `job_id` 长轮询后台任务进度直到完成，或省略 `job_id` 列出活跃与近期任务。 |
| `cellmate_cancel` | 终止运行中的后台任务及其整个进程组（同时响应 MCP `notifications/cancelled`）。 |
| `cellmate_health` | 检查插件版本、路由模式（直连设置 / 本地网关）、脱敏端点地址、CLI 可用性与活跃任务数。 |
| `cellmate_models` | 默认只读查询当前上游 `/models` 与自定义模型列表，支持 `query` 子串过滤；在 `local_gateway` 模式下可显式传 `sync_gateway: true` 同步新模型。 |

## 运行模式（双模兼容）

### 1. 插件设置直连模式（开箱即用，推荐）

在 Cage「插件」页面打开 **狱友 / Cellmate** 设置即可配置，无需在环境内安装 `systemd` 或修改 `root` 文件：

- **API Protocol** (`CELLMATE_PROTOCOL`)：`auto` / `openai-responses` / `openai-completions` / `anthropic-messages` / `google-generative-ai` / `local-gateway`
- **API Base URL** (`CELLMATE_BASE_URL`)：如 `https://api.openai.com/v1`、`https://api.deepseek.com/v1`、`https://openrouter.ai/api/v1`、`http://127.0.0.1:11434/v1`（不允许内嵌 `user:pass@`、`;params`、查询参数 `?key=` 或 `#fragment`）
- **API Key / Token** (`CELLMATE_API_KEY`)：加密保存的密钥；本地无鉴权服务（如 Ollama）可留空
- **Default Model** (`CELLMATE_DEFAULT_MODEL`)：直连模式下默认留空（可自行填写或按次传入）；`local_gateway` 模式下默认为 `gpt-6.3-astra`
- **Default Thinking Effort** (`CELLMATE_DEFAULT_EFFORT`)：`off` / `minimal` / `low` / `medium` / `high` / `xhigh`（默认 `medium`）
- **Default CLI Backend** (`CELLMATE_CLI_BACKEND`)：`pi`（默认，极简提示词、跨厂商通吃）或 `claude`
- **Custom Model IDs** (`CELLMATE_CUSTOM_MODELS`)：可选，逗号分隔的模型 ID，用于未开放 `/models` 接口的上游

### 2. 可选：本地隔离 CCR 网关模式（`vm/` 模板）

若你在环境内使用 `vm/` 目录下的配套模板部署了 `pi-gpt`、`claude-gpt` 与 `systemd` CCR 网关（OpenAI Key 仅存于 `0700` 专用账户目录，调用方仅持有本地 Token），且未在插件设置覆盖 API Key / Base URL，则本仓库版本会自动切换为 `local_gateway` 模式（默认 `gpt-6.3-astra` / `medium`）。缺失对应 wrapper 时严格 fail-closed 报错，绝不静默回退到普通 Claude 账号。

## 安全加固与权限说明（`v0.4.5`）

- **声明权限**：`["files", "commands", "network"]`（默认只读工具 `read,grep,find,ls`；严格白名单校验 `tools` / `allowed_tools`，拒绝 `null`、`-` 前缀、未知项与 `bypassPermissions`；已核对 Cage 环境内 `claude 2.1.330` 支持 `--permission-mode manual` 与 `--setting-sources ""`）。
- **最小化子进程环境与密钥脱敏**：子进程仅继承基础 OS 环境变量白名单，绝不透传 `CELLMATE_API_KEY` 或无关厂商密钥。`pi` 与 `claude` 直连均使用独立 `0700` 临时配置目录（`PI_CODING_AGENT_DIR` / `CLAUDE_CONFIG_DIR` + `XDG_CONFIG_HOME`），`claude` 直连额外传递 `--setting-sources ""` 并拒绝在空 Key 下访问非 loopback 端点（loopback 无鉴权代理注入占位 Key `cellmate-no-auth`）；显式无效 `CELLMATE_PI_BIN` / `CELLMATE_CLAUDE_BIN` 直接 fail-closed 报错；`claude` 通过 `stdin` 传 prompt，`pi` 使用 `--` 分隔。
- **防跨源重定向与日志清理**：`/models` 禁止跨源重定向转发鉴权头且限制响应体 `2 MiB`；日志写入本进程独占 `0700` 临时目录（`O_CREAT|O_EXCL|O_NOFOLLOW`、`0600`、上限 `512 KiB`），随淘汰与退出自动清理并对日志/摘要/报错/URL（含代理凭据与 JSON 键名）/回复脱敏。
- **并发、死锁与进程组回收**：消除 `CellmateJob.start()` 早期取消 ABBA 锁序死锁并清理空日志；`_SHUTTING_DOWN` 统一由 `JOBS_LOCK` 原子保护；`main()` 进入 `finally` 立即置位 `stop_event`；`_wait_proc()` 与 `_kill_process_group()` 由 `self._pgid_lock` 串行化且使用 `os.waitid(WNOWAIT)` 避免提前 reap leader，并在 leader 回收前始终执行兜底 `os.killpg(pgid, SIGKILL)`（防止 `/proc` 非原子快照漏杀交接孙进程），随后 reap 并置空 `self._pgid`；`_prepare_pi_direct_dir()`、`_cleanup_temp()` 与 `temp_dir` 注册回滚均为原子/异常安全；`_handle_ask()` 返回前（含 `wait_sec=0`）解除 `REQUEST_TO_JOB` 映射；最大并发作业数 `8`。
- **遥测与锁定依赖**：缺失本地 `pi` 时回退到精确锁死版本 `npx --yes --package @mariozechner/pi-coding-agent@0.73.1 -- pi`，并强制设置 `PI_TELEMETRY=0`、`PI_OFFLINE=1`。

## 目录结构

- `plugin.json` / `source.json` / `i18n.json` / `icon.svg` / `LICENSE` / `server.py`：插件核心文件（支持全部 15 种界面语言）。
- `install_plugin.py`：将核心插件文件复制到 `%USERPROFILE%\.claude-cage\plugins\cellmate`。
- `tests/test_cellmate.py`：离线安全、协议与 Mock 端到端回归测试（`python3 -m unittest discover -s tests -v`）。
- `vm/`（可选附加模板）：`pi-gpt`、`claude-gpt`、`ccr-openai-models` 与 `systemd` / `sudoers` 隔离网关参考配置。

> 安全提醒：本仓库不包含任何 API Key、Token 或 `.sqlite` 数据库文件。

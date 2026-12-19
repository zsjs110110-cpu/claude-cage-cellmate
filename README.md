# Claude Cage Cellmate（狱友）

一个为 **[Claude Cage](https://github.com/Lee-xeo/Claude-Cage)** 开发的 Guest MCP 插件（插件市场 ID：`cellmate`，显示名：**狱友 / Cellmate**），运行在环境内（`kind: "guest"`），让 Claude Code / Claude Desktop 可以按需摇来外部或本地大模型充当「狱友」，协同完成代码审查、第二意见、并行推理或长上下文分析任务。

> **开发初衷与适用场景**：
> - 最初用于**消耗 GPT Pro 订阅每月赠送的 OpenAI API Key 额度**，避免额外赠送额度白白过期；
> - 现已升级为**双模通用调度器**：不仅支持 OpenAI（Responses / Chat Completions），也可在插件设置中填入 **Anthropic、Google Gemini、DeepSeek、OpenRouter、本地 Ollama/vLLM/LM Studio 或任意兼容端点**，按任务需要自由切换模型与推理强度；
> - 默认采用极简提示词的 [`@mariozechner/pi-coding-agent`](https://github.com/badlogic/pi-mono)（MIT）作为底层 CLI 后端，相比重型 CLI 显著降低每轮系统提示词和缓存 Token 消耗；同时保留本地隔离网关与可选的 `claude` CLI 后端切换。

## 暴露的 MCP 工具

| 工具 | 用途 |
| --- | --- |
| `cellmate_ask` | 委派问题或工作区只读/编辑任务给 CLI 后端（默认 `backend: "pi"`、可自选 `model` 与 `effort`，默认工具 `read,grep,find,ls`）。同步等待 `wait_sec`（默认 `45s`，上限 `50s`），超时未完成自动转入后台并返回 `job_id`。 |
| `cellmate_status` | 按 `job_id` 长轮询后台任务进度直到完成，或省略 `job_id` 列出活跃与近期任务。 |
| `cellmate_cancel` | 终止运行中的后台任务及其子进程组。 |
| `cellmate_health` | 检查当前路由模式（直连设置 / 本地网关）、底层 CLI 可用性（本地 `pi`、`npx`、`claude`）、连通状态与活跃任务数。 |
| `cellmate_models` | 查询当前上游 `/models` 与自定义模型列表；在本地 CCR 网关模式下支持自动同步发现的新模型。 |

## 运行模式（双模兼容）

### 1. 开箱即用：插件设置直连模式（推荐，适用于所有插件市场用户）

在 Cage「插件」页面打开 **狱友 / Cellmate** 设置即可配置，无需在环境内安装 `systemd` 或修改 `root` 文件：

- **API Protocol** (`CELLMATE_PROTOCOL`)：`auto` / `openai-responses` / `openai-completions` / `anthropic-messages` / `google-generative-ai` / `local-gateway`
- **API Base URL** (`CELLMATE_BASE_URL`)：如 `https://api.openai.com/v1`、`https://api.deepseek.com/v1`、`https://openrouter.ai/api/v1`、`http://127.0.0.1:11434/v1`
- **API Key / Token** (`CELLMATE_API_KEY`)：加密保存的密钥；本地无鉴权服务（如 Ollama）可留空
- **Default Model** (`CELLMATE_DEFAULT_MODEL`)：未显式指定 `model` 时使用的默认模型，如 `gpt-6.3-astra`、`gpt-5.4`、`deepseek-reasoner`、`gemini-2.5-pro`
- **Default Thinking Effort** (`CELLMATE_DEFAULT_EFFORT`)：`off` / `minimal` / `low` / `medium` / `high` / `xhigh`
- **Default CLI Backend** (`CELLMATE_CLI_BACKEND`)：`pi`（默认，极简提示词、跨厂商通吃）或 `claude`
- **Custom Model IDs** (`CELLMATE_CUSTOM_MODELS`)：可选，逗号分隔的模型 ID，用于未开放 `/models` 接口的上游

运行时会自动在临时隔离目录（`0700`）生成 `models.json` 与 `256k` 自动压缩配置（`contextWindow: 278528`、`reserveTokens: 16384`），关闭遥测（`PI_TELEMETRY=0`）并优先复用本地 `pi`，缺失时按精确锁死版本回退到 `npx --yes @mariozechner/pi-coding-agent@0.73.1`。

### 2. 进阶可选：本地隔离 CCR 网关模式

若你在环境内使用仓库 `vm/` 目录下的配套模板部署了 `pi-gpt`、`claude-gpt` 与 `systemd` CCR 网关（OpenAI Key 仅存于 `0700` Root/专用账户目录，调用方仅持有本地 Token），且未在插件设置覆盖 API Key / Base URL，则 `cellmate` 会自动检测并切换为 `local_gateway` 模式，实现密钥与运行时完全隔离。

## 权限、依赖与数据流向

- **运行位置**：`kind: "guest"`（环境内运行），声明权限 `["network"]`。
- **运行时依赖**：
  - Python 3 标准库运行 MCP 服务端 `server.py`（零第三方 Python 依赖）。
  - 环境自带的 Node.js / `npx` 用于按精确版本运行 `@mariozechner/pi-coding-agent@0.73.1`（MIT 许可，启动时设置 `PI_TELEMETRY=0` 关闭安装遥测）。
- **数据流向**：
  - 仅在调用 `cellmate_ask` / `cellmate_models` / `cellmate_health` 时与用户配置的 `API Base URL`（或本地网关 `127.0.0.1`）通信；若首次运行尚未安装 `pi`，由 `npx` 从 npm 官方源拉取锁死版本 `@mariozechner/pi-coding-agent@0.73.1`。
  - 所有加密设置的 API Key 仅通过环境变量进入进程内存或临时只读权限目录，绝不在工具返回值与日志中打印。

## 本地开发与目录结构

- `plugin.json` / `i18n.json` / `icon.svg` / `LICENSE` / `server.py`：插件核心文件（支持全部 15 种界面语言，已适配官方市场规范）。
- `install_plugin.py`：将核心插件文件复制到 `%USERPROFILE%\.claude-cage\plugins\cellmate`。
- `tests/test_cellmate.py`：包含保留词检查、多语言完整性校验、多协议设置路由与 Mock MCP 端到端测试。
- `vm/`（可选附加模板，不包含在插件市场包内）：`pi-gpt`、`claude-gpt`、`ccr-openai-models` 与 `systemd` / `sudoers` 隔离网关参考配置。

> 安全提醒：本仓库不包含任何 API Key、Token 或 `.sqlite` 数据库文件。

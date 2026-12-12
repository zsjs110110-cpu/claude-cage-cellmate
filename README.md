# gpt-relay

用于 **Claude Cage VM（1P 模式）** 的原生 Guest MCP 插件 + CCR（`@musistudio/claude-code-router`）OpenAI Responses 网关集成。

> **开发初衷**：本插件开发出来的作用是**消耗 GPT Pro 订阅每个月赠送的 OpenAI API Key 额度**——让 VM 内已登录 1P 账户的 Claude Desktop / Claude Code 可以通过 `computer` MCP 直接委派任务给本地极简隔离的 `pi-gpt`（默认，基于 `@mariozechner/pi-coding-agent`）或备选 `claude-gpt` CLI，把编码/审计/第二意见等子任务跑在赠送的 OpenAI API 额度上（同时不触碰、不泄露宿主机/1P 登录态与 OpenAI Key）。

## 架构概览

1. **宿主机插件清单（Guest 模式，`permissions: []` 免弹窗）**
   - `plugin.json`、`icon.svg`、`server.py`
   - 由 Cage 自动同步进 VM `/home/<user>/.local/share/plugins/gpt-relay/`，通过 `computer` MCP 暴露工具。
2. **VM 内 CCR 网关（`systemd` 常驻）**
   - `/opt/cage-ccr` 下安装 `@musistudio/claude-code-router`，以非特权用户 `cage-ccr` 运行 `cage-ccr-openai.service`（监听 `127.0.0.1:3456` / `3458`）。
   - OpenAI API Key 保存在 `0700` 权限的 `/var/lib/cage-ccr/.claude-code-router/config.sqlite` 中，调用方仅通过 `/etc/cage-ccr/client.token` 访问本地网关。
3. **默认极简执行后端 `pi-gpt`（`vm/usr/local/bin/pi-gpt`）**
   - 基于 `/opt/cage-pi` 下的 `@mariozechner/pi-coding-agent`，直连 CCR 的 OpenAI Responses API（`http://127.0.0.1:3456/v1`，`api: "openai-responses"`）。
   - 系统提示词极简（大幅降低每轮固定输入与缓存开销），启动前自动从本地 CCR `/v1/models` 同步可用模型到 `$HOME/.pi-gpt-agent/models.json`，按 `278,528` 窗口 + `16,384` reserveTokens 在 **256k** 触发自动压缩，并默认启用 `--no-session --no-extensions --no-skills --no-prompt-templates --no-themes --offline`。
4. **备选执行后端 `claude-gpt`（`vm/usr/local/bin/claude-gpt`）**
   - 使用独立 `$HOME/.claude-gpt-home`，清除 `ANTHROPIC_API_KEY`，直连 `http://127.0.0.1:3456` 与本地 `client.token`，禁止非必要外连流量。
5. **上游模型动态拉取与同步（`vm/usr/local/sbin/ccr-openai-models`）**
   - 以 `root` 身份在内存中读取 Key 查询 `https://api.openai.com/v1/models`（通过 `curl -K -` stdin 传入 Header，不出现在进程命令行），并按需同步到 CCR（若有 `ask_gpt_cli` 活跃后台任务则自动延迟重启，防止中断在途请求）。

## 暴露的 MCP 工具

- `ask_gpt_cli`：委派任务给本地 CLI（默认 `backend: "pi"`，可选 `"claude"`；默认 `model: "gpt-6.2-sol"`、`effort: "high"`；`tools` 默认 `"read,grep,find,ls"` 并自动兼容 Claude 风格工具名；`pi` 默认禁用持久化与扩展，256k 自动压缩；同步等待窗口 `wait_sec` 默认 `45s`、上限 `50s` 以避开客户端 60s 超时，超时未完自动返回 `job_id`）。
- `gpt_job_status`：按 `job_id` 长轮询后台任务直到完成，或省略 `job_id` 列出近期/活跃任务。
- `gpt_job_cancel`：终止运行中的后台任务及其子进程组。
- `gpt_gateway_status`：查看 `cage-ccr-openai.service` 状态、CCR `/health`、已注册模型及当前活跃任务。
- `gpt_list_models`：实时拉取 OpenAI `/v1/models`（支持 `family: "gpt6" | "all"`，`gpt6` 兼容 `gpt-6+` 系列），并可在无活跃任务时自动同步注册新模型到 CCR。

## 目录说明

- `plugin.json` / `server.py` / `icon.svg`：Cage Guest MCP 插件本体
- `install_plugin.py`：将插件文件复制到 `%USERPROFILE%\.claude-cage\plugins\gpt-relay`
- `vm/usr/local/bin/pi-gpt`：VM 内默认轻量 `pi` CLI 包装脚本
- `vm/usr/local/bin/claude-gpt`：VM 内备选隔离 `claude` CLI 包装脚本
- `vm/usr/local/sbin/ccr-openai-models`：VM 内动态模型发现与同步脚本
- `vm/etc/sudoers.d/ccr-openai-models`：`sam36` 免密仅调用上述脚本的 `sudoers` 配置
- `vm/etc/systemd/system/cage-ccr-openai.service`：CCR `systemd` 服务单元模板

> 安全提醒：本仓库不包含任何 OpenAI API Key、CCR 客户端 Token 或 `.sqlite` 数据库文件；在目标 VM 部署时需自行初始化 `/var/lib/cage-ccr/.claude-code-router/config.sqlite` 与 `/etc/cage-ccr/client.token`。

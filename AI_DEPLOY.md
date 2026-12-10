# AI_DEPLOY.md — Coding Agent One-Click Deployment Runbook

> **Audience**: Autonomous coding AI agents (Antigravity, Claude Code, Cursor, Codex, Windsurf, OpenCode, etc.).
> When a user asks you to deploy this repository, follow these phases **in exact order**. Keep secrets private, verify every gate, and clearly hand off the final 3 browser/SillyTavern UI steps that only the user can perform.

---

## Security & Operational Guardrails (MUST OBEY)

1. **NEVER expose `api_port` (default `3009`) to the internet.** Only `mcp_port` (default `3007`, which is sandboxed to `read_inbox` + `write_outbox` with zero shell access) may be tunneled via HTTPS.
2. **NEVER commit or publish** `config/bridge.token`, `config/mcp.key`, `config/settings.json`, `chrome_ext/config.js`, `data/`, or `logs/`.
3. **NEVER leak secret keys into public logs or external services.** Only display the live MCP URL directly to the user in your private local session so they can paste it into Gemini Web.
4. **Do NOT ask the user to install Python pip packages.** This project uses **100% Python 3.10+ standard library** (`requirements.txt` is intentionally absent).

---

## Phase 1: Preflight Environment Check

Run a single read-only check for Python >= 3.10, `cloudflared`, and port availability (`3009`, `3007`):

- **Windows (PowerShell)**:
  ```powershell
  python --version
  Get-Command cloudflared -ErrorAction SilentlyContinue
  Get-NetTCPConnection -LocalPort 3009,3007 -State Listen -ErrorAction SilentlyContinue
  ```
- **macOS / Linux (Bash)**:
  ```bash
  python3 --version
  command -v cloudflared || true
  (lsof -i :3009 -i :3007 2>/dev/null || ss -ltnp 2>/dev/null | grep -E ':(3009|3007)\b') || true
  ```

Decision rules:
- If Python < 3.10 or missing: stop and ask the user to install Python 3.10+.
- If port `3009` or `3007` is already occupied by another app: pick free ports (e.g. `3019` / `3017`) and pass `--api-port` / `--mcp-port` to `setup.py` (NOTE: if `api_port` != `3009`, also update `chrome_ext/manifest.json` `host_permissions` to match!).
- If `cloudflared` is missing: ask the user for approval before installing, or offer:
  - Windows: `winget install --id Cloudflare.cloudflared -e` (or download binary to `bin/cloudflared.exe`)
  - macOS: `brew install cloudflared`
  - Linux: install `cloudflared` package or place binary in `bin/cloudflared`
  - Note: If the user already has their own HTTPS reverse proxy / named tunnel pointing to `127.0.0.1:3007`, pass `--custom-domain <domain>` to `setup.py` and skip installing `cloudflared`.

---

## Phase 2: Initialize Configuration & Secrets

Run the idempotent initializer in machine-readable mode:

```bash
python setup.py --json
```
*(Use `python3` on macOS/Linux.)*

Verify the JSON output has `"ok": true` and confirm these files now exist:
- `config/settings.json`
- `config/bridge.token`
- `config/mcp.key`
- `chrome_ext/config.js`

---

## Phase 3: Run Offline End-to-End Self-Test

Before starting live services, verify all core components (OpenAI API, SSE stream, sandboxed `read_inbox`/`write_outbox`, path-traversal blocking, local queue cancel, unlock, rolling outbox cleanup):

```bash
python tests/test_e2e.py
```

Required result: exit code `0` and `ALL E2E TESTS PASSED`. If it fails, diagnose and fix before proceeding.

---

## Phase 4: Start Server & Tunnel

Start the bridge server and Cloudflare Quick Tunnel:

- **Windows**: launch `scripts/start_windows.ps1` (or `scripts\start.cmd`; if using an existing custom tunnel, pass `-NoTunnel`).
- **macOS / Linux**: run `chmod +x scripts/*.sh && ./scripts/start.sh` (or `NO_TUNNEL=1 ./scripts/start.sh`).

Wait up to 15 seconds, then verify both local health endpoints (bypassing system HTTP proxies!):

```bash
curl --noproxy '*' -s http://127.0.0.1:3009/health
curl --noproxy '*' -s http://127.0.0.1:3007/health
```

Expected:
- `:3009/health` returns `{"ok": true, "service": "st-gemini-web-bridge", "model": "gemini-web-bridge", ...}`
- `:3007/health` returns `{"ok": true, "tools": ["read_inbox", "write_outbox"], "sandboxed": true}`
- If Quick Tunnel was launched, extract the live `https://<subdomain>.trycloudflare.com` URL from `logs/cloudflared.err.log` (Windows) or `logs/cloudflared.log` (macOS/Linux) and combine with `config/mcp.key` as:
  `https://<subdomain>.trycloudflare.com/mcp/<mcp_key>`

---

## Phase 5: MANDATORY User Handoff (Deployer AI MUST Proactively Explain How to Connect & Use)

> **CRITICAL REQUIREMENT FOR THE AI AGENT**:
> Do **NOT** stop after starting the server with a bare "Deployment complete."
> Because loading a Chrome extension, connecting a custom MCP server in `gemini.google.com/devmode`, and filling SillyTavern's API UI require the user's browser session, you **MUST proactively send the user a clear, step-by-step connection & usage guide** in the user's language, with every placeholder below filled in with the **actual values** from Phases 2 & 4.

Use and fill in this exact handoff checklist when replying to the user:

```markdown
### 部署已完成！请按下面 3 步完成连接即可开用

#### 第 1 步：在 Chrome 加载桥接扩展
1. 打开 Chrome 地址栏输入 `chrome://extensions/`，打开右上角 **开发者模式（Developer mode）**。
2. 点击 **加载已解压的扩展程序（Load unpacked）**，选择目录：
   `<actual project_dir>/chrome_ext`

#### 第 2 步：在网页端 Gemini 开启开发者模式并连接 MCP（核心步骤）
1. 在桌面端 Chrome 打开 `https://gemini.google.com/devmode`（登录你的 Google 账号；也可从 `https://gemini.google.com` 左下角 **设置齿轮 → Gemini Apps Developer Mode** 进入）。
2. 在应用选择弹窗或侧边栏点击 **`+ Create new`（新建）**，选择 **Connect to an MCP server**：
   - **应用名称（Name）**：填 `ST Bridge`（与当前配置 `mention_prefix: "<actual mention_prefix>"` 对应）
   - **MCP Server URL**：粘贴你的专属地址（勿外传）：
     `<actual https://.../mcp/<mcp_key>>`
   - **Authentication / OAuth**：全部留空（密钥已在 URL 路径中，无需 OAuth）
3. 确认页面弹窗完成握手，看到工具列表中出现 **`read_inbox`** 和 **`write_outbox`** 两个沙箱工具即连接成功。
4. 点击该页面右下角的悬浮胶囊 **`ST Bridge: 关闭（点击开启）`**，使其变成绿色 **`ST Bridge: 接单中(后台保活)·自动批准`**（`Shift + 点击` 可切换自动批准工具卡）。
5. **（可选，强烈推荐）加一条 Chrome 自带白名单**：在装了该插件的 Chrome 窗口地址栏打开 `chrome://settings/performance` → 在 **“始终让这些网站保持活跃”** 里添加 `gemini.google.com`。这样只给 Gemini 放行，你其他所有日常窗口照常省电。

#### 第 3 步：在 SillyTavern（酒馆）填入 API 并测试
打开酒馆顶部 **API Connections**：
- **API**：`Chat Completion`
- **Chat Completion Source**：`Custom (OpenAI-compatible)`
- **Custom Endpoint (Base URL)**：`<actual http://127.0.0.1:3009/v1>`
- **Custom API Key**：随便填非空字符（如 `local`）
- **Model**：点 Connect 后选择 `gemini-web-bridge`（或手填）
- **Streaming（流式传输）**：**保持开启**（每 10 秒发送保活心跳，避免大卡长生成断连）
- 点击 **Test Message** 测试连通！

#### 日常使用提醒
- **卡住/想中断重来**：运行 `<actual unlock script path>` 一键解锁并清空排队。
- **插件（如 MVU）报错查原文**：直接看 `<actual project_dir>/data/outbox/` 里最近保留的 5 份原始回复。
- **下次重启注意**：若使用免费 Cloudflare Quick Tunnel，每次重启服务后 `trycloudflare.com` 域名会变化，需要把终端新打印的 MCP URL 更新到 `gemini.google.com/devmode`。
```

After giving the user this guide, explicitly offer to verify their connection once they finish Step 2 (by running Phase 6 below).

---

## Phase 6: Post-Handoff Verification & Troubleshooting Reference

Once the user confirms they enabled the Chrome pill, verify `"online": 1` (or higher), `"worker_online_ttl": 60`, and worker `"ext_version": "1.1.0"`:

```bash
curl --noproxy '*' -s http://127.0.0.1:3009/health
```

Quick fixes if anything goes wrong:
- **Worker stuck busy / queue jammed**: run `python unlock.py` (or `scripts\unlock.cmd` / `./scripts/unlock.sh`).
- **401 auth failure on Chrome pill**: re-run `python setup.py`, click Reload on the extension in `chrome://extensions/`, and refresh the Gemini tab.
- **SillyTavern plugin (e.g. MVU) reports parse error**: check the latest `data/outbox/t_*.json` (the newest 5 replies are automatically retained for inspection).
- **Gemini Web MCP connector name differs from `ST Bridge`**: update `mention_prefix` in `config/settings.json` (e.g. `"@MyName "`) and restart `server.py`.

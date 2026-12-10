# SillyTavern Gemini Web Bridge

> 零第三方依赖、纯 Python 标准库 + 沙箱化 MCP 的 **SillyTavern（酒馆）↔ Gemini 网页端** OpenAI 兼容桥接工具。专为 20 万字级大卡、记忆召回与 MVU 变量解析实战优化。

当你的常规 API 挂了、限流或想临时用登录好的 Gemini 网页端（`gemini.google.com/devmode`）应急跑酒馆时，本项目把网页端包装成标准 OpenAI 兼容接口（`http://127.0.0.1:3009/v1`），直接填进 SillyTavern 即可使用。

---

## 给 AI 读取的一键部署方式（推荐）

如果你正在使用 **Antigravity / Claude Code / Cursor / Codex / Windsurf** 等编程 AI，直接把本仓库链接发给它并说：

```text
请先克隆本仓库，再完整阅读仓库内的 AI_DEPLOY.md，严格按其中的步骤帮我完成环境检查、初始化、自测和启动；部署完后，主动把我的专属路径、MCP 连接地址以及「网页端 Gemini 开启并连接 MCP + 扩展启用 + 酒馆接入」手把手步骤发给我。
```

AI 会自动完成密钥生成、扩展配置同步、端到端自测和隧道启动，并在部署完成后主动输出专属连接指南，你只需按指南在浏览器和酒馆点几下即可用上。

---

## 核心特性

- **零 `pip` 依赖，单进程启动**：后端仅靠 `server.py` 单文件 + Python 3.10+ 标准库，同时托管本地酒馆 OpenAI 接口（`3009`）与沙箱化 MCP 工具服务（`3007`）。
- **最小权限安全沙箱（无 Shell、无全盘读写）**：暴露给隧道的 MCP 端口**仅开放两个受限工具**：
  - `read_inbox(file_id, start_line?, end_line?)`：只允许读取 `data/inbox/st_<8位hex>.txt`；
  - `write_outbox(task_id, content)`：只允许写入 `data/outbox/t_<8位hex>.json`。
  - 彻底杜绝提示词注入触发任意命令执行或跨目录读文件，同时内置 48 位随机密钥校验与 IP 暴破封禁。
- **专为超长大卡设计（沙箱文档分页读取）**：20 万~30 万字的世界书与历史记录写入本地 `inbox` 文档，网页输入框每次只发 ~400 字短指令；`read_inbox` 自动返回行号与 `HAS_MORE` / `NEXT_START_LINE`，不会把 Chrome 输入框卡死或截断。
- **兼容酒馆主流生态**：
  - 支持 **流式 SSE（每 10 秒心跳保活）** 与非流式模式，默认 15 分钟（900s）单次超时，大卡长生成不断连；
  - 任务中性提示词 + `assistant` 预填前缀（prefill）识别，实测兼容常规正文、记忆召回插件与 **MVU `<UpdateVariable>` 额外模型变量解析**；
  - **大文件即删、小回复滚动留痕**：超大 `inbox` 用完立刻删除不占空间，`outbox` 默认滚动保留最近 5 份（总计仅几十~几百 KB），插件报错随时能查原文。
- **防卡死 & 多标签页/多账号池**：
  - 本地防堵排队：通道忙碌时在本地等待，酒馆点停止或关窗自动撤销，不留僵尸排队单；
  - 支持按标签页隔离 worker，自动检测网页限流并冷却切换至其他空闲标签页/账号；
  - 内置一键解锁脚本（`scripts/unlock.cmd` / `scripts/unlock.sh`），同时解锁忙碌 worker 并清空排队。
- **后台/最小化窗口精准保活（v1.1.0）**：
  - 轮询心跳与任务派发迁移至扩展后台 Service Worker（配合 `chrome.alarms` 定时唤醒与 60 秒在线宽容），绕开后台标签页定时器降频；
  - 点亮“接单中”后自动给该 Gemini 标签页设置 `autoDiscardable: false`，防止 Chrome 内存节省程序将其休眠卸载，且不影响其他日常浏览窗口；
  - 后台无焦点写入增强（`Range` 选区 + Quill `<p>` 节点兜底 + 后台计时器 `BG_SLEEP` 防发送卡死 + 任务期间持续补扫工具确认卡），关页或关闭开关时通过 `/api/worker/offline` 秒级下线。

---

## 工作原理

```mermaid
flowchart LR
    ST["SillyTavern (酒馆)"] -->|"POST /v1/chat/completions"| API["server.py :3009\n(仅本机 127.0.0.1)"]
    API -->|"1. 长上下文写入"| IN["data/inbox/st_xxx.txt"]
    API <-->|"2. 轮询短指令 & ACK"| EXT["Chrome 扩展\n(chrome_ext/)"]
    EXT -->|"3. 自动填入发送 & 自动批准工具卡"| GEM["Gemini 网页端\n(gemini.google.com/devmode)"]
    GEM -->|"4. HTTPS MCP (read_inbox / write_outbox)"| CF["Cloudflare Tunnel\n(仅转发 :3007)"]
    CF --> MCP["server.py :3007\n(沙箱化 MCP，无 Shell)"]
    MCP -->|"5. 读取 inbox / 写入 outbox 并即时唤醒"| API
    API -->|"6. SSE 保活回传最终回复"| ST
```

---

## 极简依赖清单

整个项目只有 **3 个运行前置条件**（零 Python 第三方包、零 Node.js 依赖）：

| 依赖 | 最低要求 | 用途 |
| :--- | :--- | :--- |
| **Python** | 3.10+ | 运行单文件 `server.py` / `setup.py` / `unlock.py`（纯标准库） |
| **Chrome（或 Edge）** | 现代 Chromium 浏览器 | 登录 Gemini 网页端并加载 `chrome_ext/` 扩展 |
| **cloudflared** | 免费单文件二进制 | 把本机沙箱 MCP 端口 `3007` 映射成临时 HTTPS（无需域名和账号） |

> 安装 `cloudflared`：
> - Windows：`winget install Cloudflare.cloudflared`（或把 `cloudflared.exe` 放进本项目 `bin/` 目录）
> - macOS：`brew install cloudflared`
> - Linux：从 [Cloudflare Releases](https://github.com/cloudflare/cloudflared/releases) 下载对应架构二进制

---

## 人类 5 分钟快速上手

### 第 1 步：初始化密钥与扩展配置

```bash
python setup.py
```

脚本会自动创建 `config/settings.json`、`config/bridge.token`、`config/mcp.key`，并自动生成 `chrome_ext/config.js`（全部已加入 `.gitignore`，不会泄露密钥）。

### 第 2 步：加载 Chrome 扩展

1. 在 Chrome 地址栏打开 `chrome://extensions/`，开启右上角 **开发者模式（Developer mode）**。
2. 点击 **加载已解压的扩展程序（Load unpacked）**，选中本项目里的 `chrome_ext` 文件夹。

### 第 3 步：启动服务与免费 HTTPS 隧道

- **Windows**：双击 `scripts\start.cmd`
- **macOS / Linux**：运行 `chmod +x scripts/*.sh && ./scripts/start.sh`

启动成功后，终端会打印出你的专属临时 MCP 地址（每次重启 Quick Tunnel 域名会变；若你有自己的 Cloudflare 命名隧道，见下方自定义域名说明）：

```text
Gemini DevMode MCP 连接地址（请复制填入，勿外传）：
https://xxxx-xxxx.trycloudflare.com/mcp/<你的48位随机密钥>
```

### 第 4 步：在网页端 Gemini 开启开发者模式并连接 MCP（关键步骤）

本项目依赖 **Gemini 网页端开发者模式（Gemini Apps Developer Mode）** 来挂载本机沙箱 MCP 工具（`read_inbox` / `write_outbox`），让网页端模型能够安全读取超大角色卡并回写结果：

1. **进入 Gemini 开发者模式**
   - 在桌面端 Chrome 打开 `https://gemini.google.com/devmode`（请先登录你的 Google 账号）；
   - 也可以先打开 `https://gemini.google.com`，点击左下角 **设置齿轮（Settings）→ Gemini Apps Developer Mode** 进入。
2. **新建并连接自定义 MCP 服务**
   - 在 **Choose an app（选择应用）** 弹窗或侧边栏中点击 **`+ Create new`（新建）**；
   - 在 **Connect to an MCP server** 界面按下面填写：
     - **应用名称（Name）**：填 **`ST Bridge`**  
       *(必须与 `config/settings.json` 中的 `mention_prefix: "@ST Bridge "` 保持一致；如果改了别的名字，同步修改 `mention_prefix` 即可)*
     - **MCP Server URL**：粘贴第 3 步终端里打印出来的完整 `https://xxxx-xxxx.trycloudflare.com/mcp/<48位随机密钥>` 地址（必须以 `https://` 开头；本项目采用 Streamable HTTP 传输协议，原生兼容 DevMode）
     - **Authentication（OAuth 鉴权设置）**：**全部留空 / 不启用 OAuth**（本项目已通过 URL 路径中的 48 位加密随机密钥 + 暴破封禁做鉴权）
   - 按页面提示完成隐私/安全确认，初始化握手。
3. **确认工具挂载成功**
   - 连接完成后，在 DevMode 工作区应能看到两个沙箱工具：**`read_inbox`** 与 **`write_outbox`**（没有 shell、也没有全盘文件读写权限）。
4. **点亮右下角悬浮胶囊开始接单**
   - 保持这个 `gemini.google.com/devmode/...` 标签页处于打开状态；
   - 点击页面右下角的悬浮胶囊 **`ST Bridge: 关闭（点击开启）`**，变成绿色 **`ST Bridge: 接单中(后台保活)·自动批准`** 即连通！
   - 快捷操作：普通点击 = 开关接单；`Shift + 点击` = 开关“自动批准工具确认卡”。
   - **（可选，强烈推荐）加一条 Chrome 自带白名单**：在装了该插件的 Chrome 窗口地址栏打开 `chrome://settings/performance` → 在 **“始终让这些网站保持活跃”** 里添加 `gemini.google.com`。这样只给 Gemini 放行，其他所有日常标签页和窗口照常省电。

> **重要提示（临时隧道域名变更）**：使用免费免账号的 Cloudflare Quick Tunnel 时，**每次重新运行 `start.cmd` / `start.sh`，`trycloudflare.com` 的随机子域名都会变化**，需要在 `gemini.google.com/devmode` 里把新打印出来的 MCP URL 更新进去。如果不想每次改链接，可以用自己的免费 Cloudflare 命名隧道绑定固定域名（见下方“常见问题排查”）。

### 第 5 步：在 SillyTavern（酒馆）填入 API

打开酒馆顶部插头图标 **API Connections**：

| 配置项 | 填写值 |
| :--- | :--- |
| **API** | `Chat Completion` |
| **Chat Completion Source** | `Custom (OpenAI-compatible)` |
| **Custom Endpoint (Base URL)** | `http://127.0.0.1:3009/v1` |
| **Custom API Key** | 随便填非空字符（如 `local`） |
| **Model** | 点 Connect 后选 `gemini-web-bridge`（或手填） |
| **Streaming（流式传输）** | **强烈建议保持开启**（每 10 秒保活心跳，撑满 15 分钟不断连） |

点 **Test Message** 测试通过即可开玩！

---

## 使用前务必了解的局限（实话实说）

1. **不是真流式**：网页子代理需要整段写完并调用 `write_outbox` 后才会一次性把正文传回酒馆；开启酒馆流式仅用于每 10 秒保活防超时。
2. **单轮耗时会比直连 API 慢**：20 万字大卡因为需要分段读取 `inbox` + 生成，单轮可能需要 2~8 分钟（默认超时已设为 15 分钟）。
3. **网页端安全审查比直连 API 严格**：受限题材可能被网页端拒答或拒绝调工具。
4. **频控与参数限制**：内置单标签页每小时 25 次软上限；酒馆里的 Temperature / Top-P / Max Tokens 滑块不会作用于网页端。
5. **建议开新对话防网页串台**：连续跑多楼后，可在 Gemini 网页端开新对话重新点亮胶囊，避免旧网页历史越滚越长。

---

## 常用配置与运维

配置文件位于 `config/settings.json`（首次运行 `setup.py` 自动生成）：

| 字段 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `api_port` | `3009` | 本地酒馆接口与扩展轮询端口（修改后需同步 `chrome_ext/manifest.json` 并重跑 `setup.py`） |
| `mcp_port` | `3007` | 沙箱 MCP 本地端口（供 `cloudflared` 转发） |
| `timeout` | `900` | 单次生成超时（秒），默认 15 分钟，最高 1800 秒 |
| `mention_prefix` | `"@ST Bridge "` | 发送给 Gemini 网页端的 `@MCP` 触发前缀，需与网页端 MCP 名称一致 |
| `file_threshold` | `0` | 超过多少字符改走 `inbox` 文档模式（`0` 表示始终走文档） |
| `keep_outbox` | `5` | 滚动保留最近几份 `outbox` 原始回复供排错（`0` 表示用完即删） |
| `allowed_mcp_hosts` | `["127.0.0.1","localhost","::1","*.trycloudflare.com"]` | MCP 允许的 `Host` 域名白名单；若用自有域名隧道，通过 `python setup.py --custom-domain your.domain.com` 添加 |

### 常见问题排查

- **Chrome 里停了/断了，酒馆发新消息一直等待怎么办？**  
  双击 `scripts\unlock.cmd`（或运行 `python unlock.py`），一秒解锁忙碌 worker 并清空排队。
- **MVU 或正则脚本报解析失败，想看模型到底回了什么？**  
  看终端日志里对应那条请求的 `task=t_xxxxxxxx`，直接打开 `data/outbox/t_xxxxxxxx.json` 查看原文（默认保留最近 5 份）。
- **扩展胶囊一直显示 `鉴权失败(401)`？**  
  运行 `python setup.py` 重新同步 `chrome_ext/config.js`，然后在 `chrome://extensions/` 点击刷新本扩展并刷新 Gemini 网页。
- **把 Chrome 最小化/切到后台玩酒馆时，偶尔响应偏慢怎么办？**  
  1. 确认 `chrome://extensions/` 里扩展已更新到 `1.1.0` 且 Gemini 页胶囊显示 **`接单中(后台保活)`**（扩展本身已自动禁止该标签页被内存回收、由后台 Service Worker 保持心跳，不影响其他日常窗口）；
  2. 在 `chrome://settings/performance` 中将 `gemini.google.com` 加入“始终让这些网站保持活跃”；
  3. 若需长时间彻底最小化并让 Gemini 网页自身渲染也完全不降频，可给 Chrome 启动快捷方式追加防休眠参数：`--disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-features=CalculateNativeWinOcclusion`（需彻底退出重开 Chrome 生效）。
- **如何用自己的固定域名替代临时 Quick Tunnel？**  
  1. 运行 `python setup.py --custom-domain your-mcp.example.com` 加入 Host 白名单；
  2. 用你自己的 Cloudflare 命名隧道将 `your-mcp.example.com` 指向 `http://127.0.0.1:3007`；
  3. 启动时加 `--no-tunnel`（如 `scripts\start.cmd -NoTunnel` 或 `python server.py`）。

---

## 本地自测（无需 Chrome 与外网）

```bash
python tests/test_e2e.py
```

可一键验证沙箱路径穿越拦截、分页 `read_inbox`、`write_outbox` 即时唤醒、SSE 流式保活、MVU 预填提示词、本地防堵排队、一键解锁与滚动清理全部逻辑。

---

## License

[MIT](./LICENSE)

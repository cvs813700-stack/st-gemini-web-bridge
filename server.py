#!/usr/bin/env python3
"""SillyTavern Gemini Web Bridge — Single-process, zero-dependency server.

Runs two isolated HTTP servers inside one Python 3 standard-library process:
  1. Local API (default 127.0.0.1:3009, NEVER expose to the internet):
     - OpenAI-compatible API for SillyTavern:
         GET  /v1/models
         POST /v1/chat/completions  (stream=true with SSE keep-alive & stream=false)
         GET  /health
     - Chrome Extension Bridge API (Bearer token authenticated):
         GET  /api/poll
         POST /api/ack
         POST /api/cooldown
         POST /api/worker/offline
         POST /api/worker/release   (supports clear_queue=true)

  2. Sandboxed MCP Tool Server (default 127.0.0.1:3007, expose ONLY via HTTPS tunnel):
     - POST /mcp/<secret_key>  (Stateless Streamable HTTP MCP, protocol 2025-11-25)
     - Exposes ONLY 2 strictly jailed tools (NO shell, NO arbitrary filesystem access):
         * read_inbox(file_id, start_line?, end_line?)  -> reads data/inbox/<file_id>
         * write_outbox(task_id, content)               -> writes data/outbox/<task_id>.json
"""

import argparse
import collections
import ctypes
import hmac
import json
import os
import re
import secrets
import signal
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(BASE_DIR, "config")
DATA_DIR = os.path.join(BASE_DIR, "data")
INBOX_DIR = os.path.join(DATA_DIR, "inbox")
OUTBOX_DIR = os.path.join(DATA_DIR, "outbox")

SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")
BRIDGE_TOKEN_FILE = os.path.join(CONFIG_DIR, "bridge.token")
MCP_KEY_FILE = os.path.join(CONFIG_DIR, "mcp.key")

MCP_PROTOCOL = "2025-11-25"
MODEL_ID = "gemini-web-bridge"
KEEPALIVE_INTERVAL = 10.0
LOCAL_POLL_INTERVAL = 0.5
DISPATCH_SETTLE_GAP = 2.0
READ_INBOX_MAX_CHARS = 45000

_INBOX_ID_RE = re.compile(r"^st_[0-9a-f]{8}\.txt$", re.IGNORECASE)
_TASK_ID_RE = re.compile(r"^t_[0-9a-f]{8}$", re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)

# --- Bridge rate-guard & timeout constants ---
MIN_DISPATCH_GAP = 3.0
HOURLY_SOFT_CAP = 25
WINDOW_SECONDS = 3600
ACK_BUSY_TIMEOUT = 30
RUNNING_BUSY_TIMEOUT = 960  # 16 min safety fuse (> 15 min default request timeout)
WORKER_ONLINE_TTL = 60      # Max heartbeat gap (seconds); 2x margin over 30s background alarm

# --- MCP endpoint guard constants ---
MCP_MAX_BODY = 4 * 1024 * 1024
MCP_FAIL_LIMIT = 6
MCP_FAIL_WINDOW = 600
MCP_BAN_SECONDS = 1800
MCP_RATE_LIMIT = 150
MCP_RATE_BAN = 300
LOOPBACK_IPS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


class AppConfig:
    host: str = "127.0.0.1"
    api_port: int = 3009
    mcp_port: int = 3007
    bridge_token: str = ""
    mcp_key: str = ""
    inbound_api_key: str = ""
    mention_prefix: str = "@ST Bridge "
    timeout: int = 900
    file_threshold: int = 0
    keep_outbox: int = 5
    keep_files: bool = False
    allowed_mcp_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "::1", "*.trycloudflare.com")


# --- Shared in-memory state ---
STATE_LOCK = threading.Lock()
QUEUE: collections.deque[str] = collections.deque()
TASKS: dict[str, dict] = {}
WORKERS: dict[str, dict] = {}
LAST_EXT_POLL = 0.0
EXT_TAB_INFO = ""

LOCAL_DISPATCH_LOCK = threading.Lock()
LAST_LOCAL_DISPATCH = [0.0]
OUTBOX_HISTORY_LOCK = threading.Lock()
OUTBOX_HISTORY: list[str] = []

GUARD_LOCK = threading.Lock()
MCP_FAILS: dict[str, collections.deque] = {}
MCP_BANS: dict[str, float] = {}
MCP_HITS: dict[str, collections.deque] = {}

SHUTDOWN_EVT = threading.Event()
_WIN_CTRL_HANDLER_REF = None


# ---------------------------------------------------------------------------
# Helpers: config, paths, files
# ---------------------------------------------------------------------------

def _read_text_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _load_settings() -> dict:
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _ensure_secret(file_path: str, env_name: str, nbytes: int = 24) -> str:
    val = _read_text_file(file_path) or os.environ.get(env_name, "").strip()
    if val:
        return val
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    val = secrets.token_hex(nbytes)
    with open(file_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(val + "\n")
    return val


def _safe_path_in_dir(filename: str, base_dir: str) -> str | None:
    try:
        abs_base = os.path.abspath(base_dir)
        abs_target = os.path.abspath(os.path.join(abs_base, filename))
        if os.path.commonpath([abs_target, abs_base]) != abs_base or abs_target == abs_base:
            return None
        return abs_target
    except (ValueError, OSError):
        return None


def _safe_remove_in_dir(file_path: str | None, allowed_dir: str) -> str | None:
    if not file_path:
        return None
    try:
        abs_file = os.path.abspath(file_path)
        abs_dir = os.path.abspath(allowed_dir)
        if os.path.commonpath([abs_file, abs_dir]) != abs_dir or abs_file == abs_dir:
            return None
        if os.path.isfile(abs_file):
            os.remove(abs_file)
            return os.path.basename(abs_file)
    except (OSError, ValueError):
        pass
    return None


def _atomic_write_utf8(target_path: str, content: str):
    parent = os.path.dirname(target_path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_path, target_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Prompt formatting & response extraction for SillyTavern
# ---------------------------------------------------------------------------

def _extract_content_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(p for p in parts if p)
    return str(content)


def format_conversation(messages: list) -> str:
    blocks = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip()
        name = str(msg.get("name") or "").strip()
        text = _extract_content_text(msg.get("content")).strip()
        if not text:
            continue
        attr = f' role="{role}"' + (f' name="{name}"' if name else "")
        blocks.append(f"<message{attr}>\n{text}\n</message>")
    return "\n\n".join(blocks)


def _last_nonempty_role(messages: list) -> str:
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        if _extract_content_text(msg.get("content")).strip():
            return str(msg.get("role") or "").strip().lower()
    return ""


def write_inbox_file(req_id: str, conversation: str) -> tuple[str, str, int, int]:
    """Write conversation payload to data/inbox/st_<req_id>.txt.

    Returns (file_id, full_path, line_count, char_count).
    """
    os.makedirs(INBOX_DIR, exist_ok=True)
    file_id = f"st_{req_id}.txt"
    full_path = os.path.join(INBOX_DIR, file_id)
    doc = f"[ST_REQ:{req_id}]\n<conversation>\n{conversation}\n</conversation>\n"
    _atomic_write_utf8(full_path, doc)
    line_count = doc.count("\n") + (0 if doc.endswith("\n") else 1)
    return file_id, full_path, line_count, len(doc)


def build_web_message(
    task_id: str,
    req_id: str,
    messages: list,
    file_threshold: int,
    mention_prefix: str,
) -> tuple[str, str | None, int]:
    """Build the message typed into Gemini Web.

    Returns (web_message, inbox_full_path_or_None, content_chars).
    """
    conversation = format_conversation(messages)
    content_chars = len(conversation)
    has_prefill = _last_nonempty_role(messages) == "assistant"
    prefill_rule = (
        "注意：<conversation> 末尾最后一条消息是 assistant 预填前缀（prefill），请紧接该前缀继续输出，不要重复已给定的前缀或破坏标签闭合。\n"
        if has_prefill
        else ""
    )
    prefix = mention_prefix or ""

    if content_chars >= file_threshold:
        file_id, inbox_path, line_count, file_chars = write_inbox_file(req_id, conversation)
        msg = (
            f"{prefix}[BRIDGE_TASK:{task_id}]\n"
            "【酒馆模型生成任务（沙箱文档模式）】\n"
            f"1. 请调用 `read_inbox` 工具完整读取 `file_id=\"{file_id}\"`（共 {line_count} 行 / {file_chars} 字符）。"
            "如果返回提示 `HAS_MORE: true`，务必按 `NEXT_START_LINE` 连续分段读完直至最后一行 `</conversation>`，严禁跳过。\n"
            "2. 请忽略当前网页标签页里之前任何无关对话，严格依据 `<conversation>` 内的全部设定、规则与格式要求生成回复"
            "（可能是剧情正文，也可能是记忆召回、MVU `<UpdateVariable>` 更新命令或 JSON/XML 结构化输出）。\n"
            f"{prefill_rule}"
            "3. 必须严格遵循提示词规定的标签与语法格式（例如 `<UpdateVariable>` 内只写合法更新命令，禁止擅自改写成解释或遗漏闭合标签）。\n"
            f"4. 生成完毕后，请立刻调用 `write_outbox` 工具，传入 `task_id=\"{task_id}\"` 和 `content`（直接传原始 UTF-8 回复文本，不要再包 JSON 外壳，不要夹带“已写入”“任务完成”等任何元说明）。"
        )
        return msg, inbox_path, content_chars

    msg = (
        f"{prefix}[BRIDGE_TASK:{task_id}]\n"
        "【酒馆模型生成任务】\n"
        "1. 请忽略当前网页标签页里之前任何无关对话，严格依据下方 `<conversation>` 的全部设定、规则与格式要求生成回复"
        "（可能是剧情正文，也可能是记忆召回、MVU `<UpdateVariable>` 命令或 JSON/XML 结构化输出）。\n"
        f"{prefill_rule}"
        "2. 必须严格遵循规定的标签与语法格式，严禁夹带前言后语或元说明。\n"
        f"3. 生成完毕后，请立刻调用 `write_outbox` 工具，传入 `task_id=\"{task_id}\"` 和 `content`（直接传原始 UTF-8 回复文本，不要包 JSON 外壳）。\n\n"
        "<conversation>\n"
        f"{conversation}\n"
        "</conversation>"
    )
    return msg, None, content_chars


def unwrap_reply_text(raw_text: str) -> str:
    """Return clean reply text; unwrap accidental ```json {"ok":true,"result":"..."} ``` wrapper if present."""
    stripped = raw_text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and isinstance(obj.get("result"), str) and "ok" in obj:
                return obj["result"]
        except json.JSONDecodeError:
            pass
    m = _FENCED_JSON_RE.match(stripped)
    if m:
        try:
            obj = json.loads(m.group(1).strip())
            if isinstance(obj, dict) and isinstance(obj.get("result"), str) and "ok" in obj:
                return obj["result"]
        except json.JSONDecodeError:
            pass
    return raw_text


def cleanup_task_files(inbox_path: str | None, outbox_path: str | None, ok: bool) -> list[str]:
    """Delete huge inbox immediately after success; retain rolling window of recent outbox replies."""
    if AppConfig.keep_files or not ok:
        return []
    deleted = []
    name_in = _safe_remove_in_dir(inbox_path, INBOX_DIR)
    if name_in:
        deleted.append(name_in)

    if outbox_path:
        if AppConfig.keep_outbox <= 0:
            name_out = _safe_remove_in_dir(outbox_path, OUTBOX_DIR)
            if name_out:
                deleted.append(name_out)
        else:
            with OUTBOX_HISTORY_LOCK:
                if outbox_path not in OUTBOX_HISTORY:
                    OUTBOX_HISTORY.append(outbox_path)
                while len(OUTBOX_HISTORY) > AppConfig.keep_outbox:
                    old_out = OUTBOX_HISTORY.pop(0)
                    name_old = _safe_remove_in_dir(old_out, OUTBOX_DIR)
                    if name_old:
                        deleted.append(name_old)
    return deleted


# ---------------------------------------------------------------------------
# Worker pool & task lifecycle
# ---------------------------------------------------------------------------

def _ensure_worker(wid: str) -> dict:
    """Caller must hold STATE_LOCK."""
    w = WORKERS.get(wid)
    if w is None:
        w = {
            "last_poll": 0.0,
            "busy": False,
            "busy_since": 0.0,
            "cooldown_until": 0.0,
            "used_1h": 0,
            "window_start": time.time(),
            "last_dispatch": 0.0,
            "tab": "",
            "ext_version": "legacy",
            "task_id": None,
        }
        WORKERS[wid] = w
    return w


def _roll_window(w: dict, now: float):
    if now - w.get("window_start", now) >= WINDOW_SECONDS:
        w["used_1h"] = 0
        w["window_start"] = now


def _release_worker(w: dict):
    w["busy"] = False
    w["task_id"] = None
    w["busy_since"] = 0.0


def _reconcile_workers(now: float):
    """Caller must hold STATE_LOCK."""
    for wid, w in list(WORKERS.items()):
        if not w.get("busy"):
            continue
        tid = w.get("task_id")
        if not tid or tid not in TASKS:
            _release_worker(w)
            continue
        task = TASKS[tid]
        st = task.get("status")
        if st in ("done", "send_failed", "cancelled", "timeout"):
            _release_worker(w)
            continue
        if st == "dispatched" and (now - w.get("last_dispatch", 0.0)) > ACK_BUSY_TIMEOUT:
            print(f"[bridge] worker {wid} ACK 超时 >{ACK_BUSY_TIMEOUT}s，重新入队 {tid}", flush=True)
            _release_worker(w)
            task["status"] = "queued"
            task["worker_id"] = None
            task["attempts"] = task.get("attempts", 0) + 1
            if tid not in QUEUE:
                QUEUE.appendleft(tid)
            continue
        if st == "sent":
            started_at = task.get("acked_at") or w.get("busy_since") or w.get("last_dispatch", now)
            max_run = max(RUNNING_BUSY_TIMEOUT, int(AppConfig.timeout) + 60)
            if (now - started_at) > max_run:
                print(f"[bridge] worker {wid} 运行 {tid} 超过 {max_run}s，强制释放", flush=True)
                task["status"] = "timeout"
                task["error"] = f"worker running >{max_run}s without write_outbox"
                task["event"].set()
                _release_worker(w)


def _health_snapshot() -> dict:
    now = time.time()
    with STATE_LOCK:
        _reconcile_workers(now)
        workers_list = []
        online_count = 0
        idle_ready = 0
        for wid, w in WORKERS.items():
            is_online = (now - w["last_poll"]) < WORKER_ONLINE_TTL
            cd_rem = max(0, int(w["cooldown_until"] - now))
            if is_online:
                online_count += 1
                if not w["busy"] and cd_rem <= 0:
                    idle_ready += 1
            tid = w["task_id"]
            t_status = TASKS[tid]["status"] if (tid and tid in TASKS) else None
            busy_sec = int(now - w.get("busy_since", now)) if (w["busy"] and w.get("busy_since")) else 0
            workers_list.append(
                {
                    "id": wid,
                    "online": is_online,
                    "busy": w["busy"],
                    "busy_seconds": busy_sec,
                    "cooldown_remaining": cd_rem,
                    "used_1h": w["used_1h"],
                    "tab": w["tab"],
                    "ext_version": w.get("ext_version", "legacy"),
                    "task_id": tid,
                    "task_status": t_status,
                }
            )
        ext_online = online_count > 0 or ((now - LAST_EXT_POLL) < WORKER_ONLINE_TTL)
        pending = len(QUEUE)
    return {
        "ok": True,
        "service": "st-gemini-web-bridge",
        "model": MODEL_ID,
        "ext_online": ext_online,
        "online": online_count,
        "idle_ready": idle_ready,
        "pending": pending,
        "workers": workers_list,
        "ext_tab": EXT_TAB_INFO,
        "auth_enabled": bool(AppConfig.bridge_token),
        "timeout": AppConfig.timeout,
        "keep_outbox": AppConfig.keep_outbox,
        "worker_online_ttl": WORKER_ONLINE_TTL,
    }


def release_workers_and_queue(worker_id: str = "", clear_queue: bool = True, reason: str = "manually released") -> dict:
    released = []
    cleared_queue = []
    with STATE_LOCK:
        targets = (
            [worker_id]
            if (worker_id and worker_id in WORKERS)
            else (list(WORKERS.keys()) if not worker_id else [])
        )
        for k in targets:
            w = WORKERS[k]
            old_tid = w.get("task_id")
            if old_tid and old_tid in TASKS and TASKS[old_tid].get("status") in ("dispatched", "sent"):
                TASKS[old_tid]["status"] = "cancelled"
                TASKS[old_tid]["error"] = reason
                TASKS[old_tid]["event"].set()
            _release_worker(w)
            released.append({"worker_id": k, "released_task_id": old_tid})

        if clear_queue:
            while QUEUE:
                qtid = QUEUE.popleft()
                qtask = TASKS.get(qtid)
                if qtask and qtask.get("status") == "queued":
                    qtask["status"] = "cancelled"
                    qtask["error"] = reason
                    qtask["event"].set()
                cleared_queue.append(qtid)
    return {"ok": True, "released": released, "cleared_queue": cleared_queue}


def execute_generation(
    messages: list,
    req_id: str,
    timeout: int,
    cancel_evt: threading.Event | None = None,
    dispatched_evt: threading.Event | None = None,
) -> tuple[dict, str | None, str | None, int]:
    """Wait locally for an idle worker, enqueue task, wait for write_outbox, return result."""
    started = time.time()
    deadline = started + timeout
    logged_wait = False
    offline_streak = 0

    task_id: str | None = None
    inbox_path: str | None = None
    content_chars = 0

    # Phase 1: Wait locally until an idle Chrome worker is available (never pollutes QUEUE).
    while True:
        if SHUTDOWN_EVT.is_set():
            return {"ok": False, "error": "桥接服务正在关闭，请求已取消"}, None, None, 0
        if cancel_evt is not None and cancel_evt.is_set():
            return {"ok": False, "error": "酒馆客户端已断开，排队任务已取消"}, None, None, 0
        if time.time() >= deadline:
            return {
                "ok": False,
                "error": f"等待空闲网页子代理超时 ({timeout}s)，请检查 Chrome 或运行一键解锁脚本",
            }, None, None, 0

        with LOCAL_DISPATCH_LOCK:
            snap = _health_snapshot()
            if snap["online"] <= 0:
                offline_streak += 1
                if offline_streak >= 6:
                    return {
                        "ok": False,
                        "error": "Chrome 网页子代理离线 (online=0)，请打开 Gemini 网页并开启扩展胶囊开关",
                    }, None, None, 0
            else:
                offline_streak = 0
                since_last = time.time() - LAST_LOCAL_DISPATCH[0]
                if snap["idle_ready"] > 0 and snap["pending"] == 0 and since_last >= DISPATCH_SETTLE_GAP:
                    task_id = f"t_{uuid.uuid4().hex[:8]}"
                    web_msg, inbox_path, content_chars = build_web_message(
                        task_id=task_id,
                        req_id=req_id,
                        messages=messages,
                        file_threshold=AppConfig.file_threshold,
                        mention_prefix=AppConfig.mention_prefix,
                    )
                    evt = threading.Event()
                    task = {
                        "id": task_id,
                        "req_id": req_id,
                        "message": web_msg,
                        "status": "queued",
                        "error": None,
                        "result": None,
                        "outbox_path": os.path.join(OUTBOX_DIR, f"{task_id}.json"),
                        "created_at": time.time(),
                        "worker_id": None,
                        "attempts": 0,
                        "event": evt,
                    }
                    with STATE_LOCK:
                        TASKS[task_id] = task
                        QUEUE.append(task_id)
                    LAST_LOCAL_DISPATCH[0] = time.time()
                    if dispatched_evt is not None:
                        dispatched_evt.set()
                    mode_info = f"file={os.path.basename(inbox_path)}" if inbox_path else "inline"
                    print(
                        f"[{time.strftime('%H:%M:%S')}] [ST->{req_id}] task={task_id} messages={len(messages)} chars={content_chars} mode={mode_info} dispatching...",
                        flush=True,
                    )
                    break

                if not logged_wait:
                    logged_wait = True
                    busy_info = [
                        f"{w['task_id'] or '?'}({w['busy_seconds']}s)"
                        for w in snap["workers"]
                        if w["busy"]
                    ]
                    print(
                        f"[{time.strftime('%H:%M:%S')}] [ST->{req_id}] 通道忙碌 (busy={busy_info}, pending={snap['pending']})，在本地等待空闲（停止/关窗自动取消）...",
                        flush=True,
                    )

        wait_slice = min(LOCAL_POLL_INTERVAL, max(0.05, deadline - time.time()))
        if cancel_evt is not None:
            if cancel_evt.wait(timeout=wait_slice):
                return {"ok": False, "error": "酒馆客户端已断开，排队任务已取消"}, None, None, 0
        else:
            if SHUTDOWN_EVT.wait(timeout=wait_slice):
                return {"ok": False, "error": "桥接服务正在关闭，请求已取消"}, None, None, 0

    # Phase 2: Wait for MCP `write_outbox` (instant wakeup via threading.Event).
    assert task_id is not None
    task = TASKS[task_id]
    evt = task["event"]
    while time.time() < deadline:
        if SHUTDOWN_EVT.is_set():
            return {"ok": False, "task_id": task_id, "error": "桥接服务正在关闭"}, inbox_path, task["outbox_path"], content_chars
        remaining = max(0.1, min(1.0, deadline - time.time()))
        if evt.wait(timeout=remaining):
            break

    with STATE_LOCK:
        st = task["status"]
        err = task["error"]
        res_text = task["result"]
        out_path = task["outbox_path"]
        elapsed = round(time.time() - started, 1)
        if st == "done" and res_text is not None:
            return {
                "ok": True,
                "task_id": task_id,
                "result": unwrap_reply_text(res_text),
                "elapsed": elapsed,
            }, inbox_path, out_path, content_chars
        if st == "send_failed":
            return {
                "ok": False,
                "task_id": task_id,
                "error": f"Chrome 扩展发送失败: {err}",
                "elapsed": elapsed,
            }, inbox_path, out_path, content_chars
        if st == "cancelled":
            return {
                "ok": False,
                "task_id": task_id,
                "error": f"任务已取消: {err or 'cancelled'}",
                "elapsed": elapsed,
            }, inbox_path, out_path, content_chars
        if st == "queued":
            task["status"] = "timeout"
            try:
                QUEUE.remove(task_id)
            except ValueError:
                pass

    return {
        "ok": False,
        "task_id": task_id,
        "error": f"等待网页子代理回复超时 ({timeout}s)。请检查 Chrome 页面是否仍在生成，或运行一键解锁脚本。",
        "elapsed": round(time.time() - started, 1),
    }, inbox_path, out_path, content_chars


# ---------------------------------------------------------------------------
# Sandboxed MCP Tool Handlers (ONLY read_inbox + write_outbox)
# ---------------------------------------------------------------------------

def mcp_tool_read_inbox(args: dict) -> str:
    file_id = str(args.get("file_id") or "").strip()
    if not _INBOX_ID_RE.match(file_id):
        raise ValueError("invalid file_id: must match st_<8hex>.txt")
    target = _safe_path_in_dir(file_id, INBOX_DIR)
    if not target or not os.path.isfile(target):
        raise FileNotFoundError(f"inbox file not found: {file_id}")

    with open(target, "r", encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()

    total = len(lines)
    start_line = max(1, int(args.get("start_line") or 1))
    end_line = int(args.get("end_line") or total)
    end_line = max(start_line, min(end_line, total))

    chunks = []
    acc = 0
    last_sent = start_line - 1
    for line_no in range(start_line, end_line + 1):
        piece = lines[line_no - 1]
        if chunks and acc + len(piece) > READ_INBOX_MAX_CHARS:
            break
        chunks.append(piece)
        acc += len(piece)
        last_sent = line_no

    has_more = last_sent < total
    next_line = last_sent + 1 if has_more else None
    header = (
        f"FILE: {file_id} | LINES: {start_line}-{last_sent} / {total} "
        f"| HAS_MORE: {'true' if has_more else 'false'}"
        + (f" | NEXT_START_LINE: {next_line}" if has_more else "")
        + "\n---\n"
    )
    return header + "".join(chunks)


def mcp_tool_write_outbox(args: dict) -> str:
    task_id = str(args.get("task_id") or "").strip()
    if not _TASK_ID_RE.match(task_id):
        raise ValueError("invalid task_id: must match t_<8hex>")
    content = args.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("content must be a non-empty string")

    target = _safe_path_in_dir(f"{task_id}.json", OUTBOX_DIR)
    if not target:
        raise ValueError("invalid outbox target path")

    _atomic_write_utf8(target, content)

    now = time.time()
    with STATE_LOCK:
        task = TASKS.get(task_id)
        if task is not None:
            task["result"] = content
            task["status"] = "done"
            task["finished_at"] = now
            wid = task.get("worker_id")
            if wid and wid in WORKERS and WORKERS[wid].get("task_id") == task_id:
                _release_worker(WORKERS[wid])
            task["event"].set()
        else:
            # Release any worker still holding this task_id if present.
            for w in WORKERS.values():
                if w.get("task_id") == task_id:
                    _release_worker(w)

    return f"ok: wrote {len(content)} chars for {task_id}"


MCP_TOOLS = [
    {
        "name": "read_inbox",
        "description": (
            "Read a SillyTavern prompt file from the sandboxed inbox directory by file_id "
            "(e.g. 'st_a1b2c3d4.txt'). Supports pagination via start_line and end_line; "
            "if HAS_MORE is true, call again with NEXT_START_LINE until the entire file is read."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "Exact file_id like st_a1b2c3d4.txt"},
                "start_line": {"type": "integer", "description": "1-based start line (default 1)"},
                "end_line": {"type": "integer", "description": "1-based inclusive end line (optional)"},
            },
            "required": ["file_id"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "write_outbox",
        "description": (
            "Submit the final generated reply for a SillyTavern bridge task by task_id "
            "(e.g. 't_a1b2c3d4'). Pass the raw UTF-8 reply text directly in content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Exact task_id like t_a1b2c3d4"},
                "content": {"type": "string", "description": "Final raw UTF-8 reply text to send back to SillyTavern"},
            },
            "required": ["task_id", "content"],
        },
        "annotations": {"destructiveHint": False},
    },
]

MCP_HANDLERS = {
    "read_inbox": mcp_tool_read_inbox,
    "write_outbox": mcp_tool_write_outbox,
}


# ---------------------------------------------------------------------------
# HTTP Server 1: Local OpenAI-Compatible API + Chrome Extension Bridge
# ---------------------------------------------------------------------------

def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 2) if text else 0


class LocalApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if args and "/api/poll" in str(args[0]):
            return
        print(f"[{time.strftime('%H:%M:%S')}] [api] {fmt % args}", flush=True)

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-Bridge-Worker, X-Bridge-Tab, X-Bridge-Ext-Version",
        )

    def _send_json(self, code: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _send_openai_error(self, code: int, message: str, err_type: str = "server_error", err_code: str = "bridge_error"):
        self._send_json(
            code,
            {"error": {"message": message, "type": err_type, "param": None, "code": err_code}},
        )

    def _bridge_auth_ok(self) -> bool:
        if not AppConfig.bridge_token:
            return True
        expected = f"Bearer {AppConfig.bridge_token}"
        return hmac.compare_digest((self.headers.get("Authorization") or "").strip(), expected)

    def _openai_auth_ok(self) -> bool:
        if not AppConfig.inbound_api_key:
            return True
        expected = f"Bearer {AppConfig.inbound_api_key}"
        return hmac.compare_digest((self.headers.get("Authorization") or "").strip(), expected)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        global LAST_EXT_POLL, EXT_TAB_INFO
        path = urlparse(self.path).path.rstrip("/") or "/"

        if path == "/health":
            return self._send_json(200, _health_snapshot())

        if path in ("/v1/models", "/models"):
            if not self._openai_auth_ok():
                return self._send_openai_error(401, "Invalid API key.", "invalid_request_error", "invalid_api_key")
            return self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {
                            "id": MODEL_ID,
                            "object": "model",
                            "created": 1700000000,
                            "owned_by": "st-gemini-web-bridge",
                        }
                    ],
                },
            )

        if path == "/api/poll":
            if not self._bridge_auth_ok():
                return self._send_json(401, {"ok": False, "error": "unauthorized"})
            now = time.time()
            wid = (self.headers.get("X-Bridge-Worker") or "default").strip() or "default"
            tab = self.headers.get("X-Bridge-Tab", "")
            ext_ver = (self.headers.get("X-Bridge-Ext-Version") or "").strip() or "legacy"
            with STATE_LOCK:
                LAST_EXT_POLL = now
                EXT_TAB_INFO = tab
                w = _ensure_worker(wid)
                w["last_poll"] = now
                w["tab"] = tab
                w["ext_version"] = ext_ver
                _roll_window(w, now)
                _reconcile_workers(now)

                cooldown_rem = max(0, int(w["cooldown_until"] - now))
                if now >= w["cooldown_until"] and not w["busy"] and QUEUE:
                    while QUEUE and (TASKS.get(QUEUE[0]) or {}).get("status") != "queued":
                        QUEUE.popleft()
                    tid = QUEUE[0] if QUEUE else None
                    task = TASKS.get(tid) if tid else None
                    if task and task["status"] == "queued":
                        aged = (now - task["created_at"]) >= 30

                        def gap_ok(ww):
                            return (now - ww.get("last_dispatch", 0.0)) >= MIN_DISPATCH_GAP

                        def under_cap(ww):
                            _roll_window(ww, now)
                            return ww.get("used_1h", 0) < HOURLY_SOFT_CAP

                        idle = [
                            x
                            for x, ww in WORKERS.items()
                            if (now - ww["last_poll"]) < WORKER_ONLINE_TTL
                            and not ww["busy"]
                            and now >= ww["cooldown_until"]
                            and gap_ok(ww)
                        ]
                        eligible = [x for x in idle if under_cap(WORKERS[x])]
                        if not eligible and aged:
                            eligible = idle
                        if wid in eligible:
                            QUEUE.popleft()
                            task["worker_id"] = wid
                            task["status"] = "dispatched"
                            w["busy"] = True
                            w["busy_since"] = now
                            w["task_id"] = tid
                            w["last_dispatch"] = now
                            return self._send_json(
                                200,
                                {
                                    "task": {"id": tid, "message": task["message"]},
                                    "worker_id": wid,
                                    "cooldown_remaining": 0,
                                },
                            )
                        return self._send_json(
                            200,
                            {
                                "task": None,
                                "worker_id": wid,
                                "cooldown_remaining": cooldown_rem,
                                "rate_limited": 1,
                                "busy": w["busy"],
                                "task_id": w["task_id"],
                            },
                        )

                return self._send_json(
                    200,
                    {
                        "task": None,
                        "worker_id": wid,
                        "cooldown_remaining": cooldown_rem,
                        "busy": w["busy"],
                        "task_id": w["task_id"],
                    },
                )

        return self._send_openai_error(404, f"Unknown path: {path}", "invalid_request_error", "not_found")

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"

        if path in ("/v1/chat/completions", "/chat/completions"):
            return self._handle_chat_completions()

        if path in ("/api/ack", "/api/cooldown", "/api/worker/offline", "/api/worker/release"):
            if not self._bridge_auth_ok():
                return self._send_json(401, {"ok": False, "error": "unauthorized"})
            try:
                body = self._read_json()
            except Exception as exc:
                return self._send_json(400, {"ok": False, "error": f"invalid json: {exc}"})

            if path == "/api/ack":
                return self._handle_ack(body)
            if path == "/api/cooldown":
                return self._handle_cooldown(body)
            if path == "/api/worker/offline":
                return self._handle_worker_offline(body)
            if path == "/api/worker/release":
                res = release_workers_and_queue(
                    worker_id=str(body.get("worker_id") or "").strip(),
                    clear_queue=bool(body.get("clear_queue", True)),
                    reason="manually released",
                )
                return self._send_json(200, res)

        return self._send_openai_error(404, f"Unknown path: {path}", "invalid_request_error", "not_found")

    def _handle_ack(self, body: dict):
        tid = str(body.get("task_id", "")).strip()
        ok = bool(body.get("ok", True))
        err = body.get("error")
        wid = str(body.get("worker_id") or "").strip()
        now = time.time()
        with STATE_LOCK:
            task = TASKS.get(tid)
            if task:
                if not wid:
                    wid = task.get("worker_id") or "default"
                task["error"] = err
            if wid:
                w = _ensure_worker(wid)
                if ok:
                    _roll_window(w, now)
                    w["used_1h"] += 1
                    if task and task["status"] == "done":
                        if w.get("task_id") == tid:
                            _release_worker(w)
                    else:
                        if task:
                            task["status"] = "sent"
                            task["acked_at"] = now
                        w["busy"] = True
                        w["task_id"] = tid
                        if not w.get("busy_since"):
                            w["busy_since"] = now
                else:
                    print(f"[{time.strftime('%H:%M:%S')}] [bridge] ACK failed worker={wid} task={tid}: {err}", flush=True)
                    if task:
                        task["status"] = "send_failed"
                        task["event"].set()
                    if not tid or w.get("task_id") == tid:
                        _release_worker(w)
            elif task:
                task["status"] = "sent" if ok else "send_failed"
                if not ok:
                    task["event"].set()
        return self._send_json(200, {"ok": True})

    def _handle_worker_offline(self, body: dict):
        global LAST_EXT_POLL
        wid = str(body.get("worker_id") or "").strip()
        with STATE_LOCK:
            if wid and wid in WORKERS:
                WORKERS[wid]["last_poll"] = 0.0
            LAST_EXT_POLL = max((ww.get("last_poll", 0.0) for ww in WORKERS.values()), default=0.0)
        return self._send_json(200, {"ok": True, "worker_id": wid})

    def _handle_cooldown(self, body: dict):
        wid = str(body.get("worker_id") or "default").strip() or "default"
        tid = str(body.get("task_id") or "").strip()
        minutes = max(1, int(body.get("minutes") or 60))
        now = time.time()
        requeued = False
        with STATE_LOCK:
            w = _ensure_worker(wid)
            w["cooldown_until"] = now + minutes * 60
            _release_worker(w)
            task = TASKS.get(tid) if tid else None
            if task and task["status"] in ("dispatched", "sent"):
                task["status"] = "queued"
                task["worker_id"] = None
                task["attempts"] = task.get("attempts", 0) + 1
                QUEUE.appendleft(tid)
                requeued = True
        return self._send_json(200, {"ok": True, "requeued": requeued})

    def _handle_chat_completions(self):
        if not self._openai_auth_ok():
            return self._send_openai_error(401, "Invalid API key.", "invalid_request_error", "invalid_api_key")
        try:
            body = self._read_json()
        except Exception as exc:
            return self._send_openai_error(400, f"Invalid JSON body: {exc}", "invalid_request_error", "invalid_json")

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return self._send_openai_error(400, "messages must be a non-empty list.", "invalid_request_error", "invalid_messages")

        snap = _health_snapshot()
        if snap["online"] <= 0:
            return self._send_openai_error(
                503,
                "当前 Chrome 网页子代理在线数为 0。请打开登录了 Gemini 的 Chrome 标签页，并点击右下角悬浮胶囊开启桥接。",
                "bridge_unavailable",
                "no_online_workers",
            )

        model = str(body.get("model") or MODEL_ID)
        stream = bool(body.get("stream", False))
        req_id = uuid.uuid4().hex[:8]
        completion_id = f"chatcmpl-{req_id}"
        created = int(time.time())

        if not stream:
            self._handle_non_stream(completion_id, created, model, messages, req_id)
        else:
            self._handle_stream(completion_id, created, model, messages, req_id)

    def _handle_non_stream(self, completion_id: str, created: int, model: str, messages: list, req_id: str):
        res, inbox_path, outbox_path, content_chars = execute_generation(
            messages=messages, req_id=req_id, timeout=AppConfig.timeout
        )
        if not res.get("ok"):
            err_msg = str(res.get("error") or "未知错误")
            print(f"[{time.strftime('%H:%M:%S')}] [ST<-{req_id}] FAIL: {err_msg}", flush=True)
            return self._send_openai_error(502, err_msg, "bridge_error", "generation_failed")

        reply_text = str(res.get("result") or "")
        deleted = cleanup_task_files(inbox_path, outbox_path, ok=True)
        clean_note = f" cleaned={deleted}" if deleted else ""
        print(
            f"[{time.strftime('%H:%M:%S')}] [ST<-{req_id}] OK ({res.get('elapsed')}s) task={res.get('task_id')} reply_chars={len(reply_text)}{clean_note}",
            flush=True,
        )
        prompt_tokens = max(1, content_chars // 2) if content_chars else 0
        completion_tokens = _estimate_tokens(reply_text)
        return self._send_json(
            200,
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": reply_text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
        )

    def _write_sse(self, line: str) -> bool:
        try:
            self.wfile.write(line.encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _handle_stream(self, completion_id: str, created: int, model: str, messages: list, req_id: str):
        result_box: dict = {}
        done_evt = threading.Event()
        cancel_evt = threading.Event()
        dispatched_evt = threading.Event()

        def worker():
            try:
                res, inbox_path, outbox_path, _chars = execute_generation(
                    messages=messages,
                    req_id=req_id,
                    timeout=AppConfig.timeout,
                    cancel_evt=cancel_evt,
                    dispatched_evt=dispatched_evt,
                )
                result_box["res"] = res
                result_box["deleted"] = cleanup_task_files(inbox_path, outbox_path, ok=bool(res.get("ok")))
            except Exception as exc:
                result_box["res"] = {"ok": False, "error": str(exc)}
            finally:
                done_evt.set()

        threading.Thread(target=worker, daemon=True).start()

        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._cors_headers()
        self.end_headers()

        init_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
        }
        if not self._write_sse(f"data: {json.dumps(init_chunk, ensure_ascii=False)}\n\n"):
            cancel_evt.set()
            return

        while not done_evt.wait(timeout=KEEPALIVE_INTERVAL):
            if not self._write_sse(": keep-alive\n\n"):
                cancel_evt.set()
                if dispatched_evt.is_set():
                    print(
                        f"[{time.strftime('%H:%M:%S')}] [ST<-{req_id}] 酒馆已断开；若已在 Chrome 停止生成，可运行一键解锁脚本",
                        flush=True,
                    )
                else:
                    print(
                        f"[{time.strftime('%H:%M:%S')}] [ST<-{req_id}] 酒馆已断开，本地等待任务已自动取消",
                        flush=True,
                    )
                return

        res = result_box.get("res") or {"ok": False, "error": "桥接未返回结果"}
        if res.get("ok"):
            reply_text = str(res.get("result") or "")
            deleted = result_box.get("deleted") or []
            clean_note = f" cleaned={deleted}" if deleted else ""
            print(
                f"[{time.strftime('%H:%M:%S')}] [ST<-{req_id}] OK ({res.get('elapsed')}s) task={res.get('task_id')} reply_chars={len(reply_text)}{clean_note}",
                flush=True,
            )
        else:
            err_msg = str(res.get("error") or "未知错误")
            print(f"[{time.strftime('%H:%M:%S')}] [ST<-{req_id}] FAIL: {err_msg}", flush=True)
            reply_text = f"[酒馆桥接报错] {err_msg}"

        for i in range(0, len(reply_text), 240):
            chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"content": reply_text[i : i + 240]}, "finish_reason": None}],
            }
            if not self._write_sse(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"):
                return

        end_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        self._write_sse(f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n")
        self._write_sse("data: [DONE]\n\n")


# ---------------------------------------------------------------------------
# HTTP Server 2: Sandboxed MCP Tool Endpoint (only exposed port via tunnel)
# ---------------------------------------------------------------------------

def _trim_dq(dq: collections.deque, now: float, window: float):
    while dq and now - dq[0] > window:
        dq.popleft()


def _mcp_client_ip(handler: BaseHTTPRequestHandler) -> str:
    remote = handler.client_address[0]
    if remote in LOOPBACK_IPS:
        cf = handler.headers.get("CF-Connecting-IP")
        if cf:
            return cf.strip()
        xff = handler.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()
    return remote


def _mcp_host_ok(handler: BaseHTTPRequestHandler) -> bool:
    allowed = AppConfig.allowed_mcp_hosts
    if not allowed or "*" in allowed:
        return True
    host = (handler.headers.get("Host") or "").split(":")[0].strip().lower()
    if not host:
        return False
    for pattern in allowed:
        pat = pattern.strip().lower()
        if not pat:
            continue
        if pat.startswith("*."):
            suffix = pat[1:]  # ".trycloudflare.com"
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == pat:
            return True
    return False


def _mcp_guard(handler: BaseHTTPRequestHandler) -> tuple[bool, str]:
    ip = _mcp_client_ip(handler)
    now = time.time()
    with GUARD_LOCK:
        until = MCP_BANS.get(ip)
        if until:
            if until > now:
                return False, ip
            MCP_BANS.pop(ip, None)
            MCP_FAILS.pop(ip, None)
        dq = MCP_HITS.setdefault(ip, collections.deque())
        _trim_dq(dq, now, 60)
        if len(dq) >= MCP_RATE_LIMIT:
            MCP_BANS[ip] = now + MCP_RATE_BAN
            MCP_HITS.pop(ip, None)
            return False, ip
        dq.append(now)
        if len(MCP_HITS) > 4000:
            MCP_HITS.clear()
    return True, ip


def _mcp_note_fail(ip: str):
    now = time.time()
    with GUARD_LOCK:
        dq = MCP_FAILS.setdefault(ip, collections.deque())
        _trim_dq(dq, now, MCP_FAIL_WINDOW)
        dq.append(now)
        if len(dq) >= MCP_FAIL_LIMIT:
            MCP_BANS[ip] = now + MCP_BAN_SECONDS
            MCP_FAILS.pop(ip, None)
            MCP_HITS.pop(ip, None)


class McpToolHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "st-bridge-mcp"

    def log_message(self, fmt, *args):
        # Avoid leaking secret MCP key path into console logs.
        msg = fmt % args
        if AppConfig.mcp_key and AppConfig.mcp_key in msg:
            msg = msg.replace(AppConfig.mcp_key, "<redacted>")
        print(f"[{time.strftime('%H:%M:%S')}] [mcp] {msg}", flush=True)

    def _send(self, code: int, payload=None):
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health" and self.client_address[0] in LOOPBACK_IPS:
            return self._send(200, {"ok": True, "tools": [t["name"] for t in MCP_TOOLS], "sandboxed": True})
        return self._send(404, {"error": "not found"})

    def do_HEAD(self):
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_OPTIONS(self):
        return self._send(404, {"error": "not found"})

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS

    def do_POST(self):
        ok, ip = _mcp_guard(self)
        if not ok or not _mcp_host_ok(self):
            return self._send(404, {"error": "not found"})

        path = self.path.split("?")[0]
        if not hmac.compare_digest(path, "/mcp/" + AppConfig.mcp_key):
            _mcp_note_fail(ip)
            time.sleep(0.08)
            return self._send(404, {"error": "not found"})

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "bad length"}})
        if length > MCP_MAX_BODY:
            return self._send(413, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "payload too large"}})

        try:
            req = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})

        method, rid = req.get("method"), req.get("id")

        if method == "initialize":
            return self._send(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": MCP_PROTOCOL,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "st-gemini-web-bridge", "version": "1.1.0"},
                        "instructions": (
                            "Sandboxed SillyTavern bridge helper. Use read_inbox(file_id) to read the full "
                            "prompt file (paginating if HAS_MORE is true), then call write_outbox(task_id, content) "
                            "with the raw UTF-8 reply text."
                        ),
                    },
                },
            )

        if method in ("notifications/initialized", "notifications/cancelled"):
            return self._send(202, None)

        if method == "ping":
            return self._send(200, {"jsonrpc": "2.0", "id": rid, "result": {}})

        if method == "tools/list":
            return self._send(200, {"jsonrpc": "2.0", "id": rid, "result": {"tools": MCP_TOOLS}})

        if method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            handler = MCP_HANDLERS.get(name)
            if not handler:
                return self._send(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True},
                    },
                )
            try:
                text = handler(params.get("arguments") or {})
                is_err = False
            except Exception as exc:
                text = f"[ERROR] {exc}"
                is_err = True
            return self._send(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"content": [{"type": "text", "text": text}], "isError": is_err},
                },
            )

        return self._send(
            200,
            {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}},
        )


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _install_shutdown_hooks():
    global _WIN_CTRL_HANDLER_REF

    def _on_signal(_signum, _frame):
        SHUTDOWN_EVT.set()
        release_workers_and_queue(clear_queue=True, reason="server stopping")
        raise KeyboardInterrupt()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    if os.name == "nt":
        try:
            handler_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

            def _win_ctrl(ctrl_type: int) -> bool:
                if ctrl_type in (0, 1, 2, 5, 6):
                    SHUTDOWN_EVT.set()
                    release_workers_and_queue(clear_queue=True, reason="window closed")
                return False

            _WIN_CTRL_HANDLER_REF = handler_type(_win_ctrl)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_WIN_CTRL_HANDLER_REF, True)
        except Exception:
            pass


def main():
    settings = _load_settings()

    parser = argparse.ArgumentParser(description="SillyTavern Gemini Web Bridge (All-in-One)")
    parser.add_argument("--host", default=settings.get("host", "127.0.0.1"))
    parser.add_argument("--api-port", type=int, default=int(settings.get("api_port", 3009)))
    parser.add_argument("--mcp-port", type=int, default=int(settings.get("mcp_port", 3007)))
    parser.add_argument("--timeout", type=int, default=int(settings.get("timeout", 900)))
    parser.add_argument("--prefix", default=settings.get("mention_prefix", "@ST Bridge "))
    parser.add_argument("--file-threshold", type=int, default=int(settings.get("file_threshold", 0)))
    parser.add_argument("--keep-outbox", type=int, default=int(settings.get("keep_outbox", 5)))
    parser.add_argument("--keep-files", action="store_true", default=bool(settings.get("keep_files", False)))
    parser.add_argument("--inbound-api-key", default=str(settings.get("inbound_api_key", "")))
    parser.add_argument(
        "--allowed-hosts",
        default=",".join(settings.get("allowed_mcp_hosts", ["127.0.0.1", "localhost", "::1", "*.trycloudflare.com"])),
        help="Comma-separated allowed Host headers for MCP server (supports *.domain or *)",
    )
    args = parser.parse_args()

    os.makedirs(INBOX_DIR, exist_ok=True)
    os.makedirs(OUTBOX_DIR, exist_ok=True)

    AppConfig.host = args.host
    AppConfig.api_port = args.api_port
    AppConfig.mcp_port = args.mcp_port
    AppConfig.timeout = max(30, min(int(args.timeout), 1800))
    AppConfig.mention_prefix = args.prefix
    AppConfig.file_threshold = max(0, int(args.file_threshold))
    AppConfig.keep_outbox = max(0, int(args.keep_outbox))
    AppConfig.keep_files = bool(args.keep_files)
    AppConfig.inbound_api_key = args.inbound_api_key.strip()
    AppConfig.allowed_mcp_hosts = tuple(h.strip() for h in args.allowed_hosts.split(",") if h.strip())
    AppConfig.bridge_token = _ensure_secret(BRIDGE_TOKEN_FILE, "ST_BRIDGE_TOKEN", nbytes=24)
    AppConfig.mcp_key = _ensure_secret(MCP_KEY_FILE, "ST_MCP_KEY", nbytes=24)

    _install_shutdown_hooks()

    api_srv = ReusableThreadingHTTPServer((AppConfig.host, AppConfig.api_port), LocalApiHandler)
    mcp_srv = ReusableThreadingHTTPServer((AppConfig.host, AppConfig.mcp_port), McpToolHandler)

    mcp_thread = threading.Thread(target=mcp_srv.serve_forever, daemon=True, name="mcp-http")
    mcp_thread.start()

    clean_desc = "全部保留" if AppConfig.keep_files else f"inbox即删 / outbox滚动保留最近{AppConfig.keep_outbox}份"
    print("=" * 68, flush=True)
    print(f"[st-bridge] SillyTavern OpenAI 接口 : http://{AppConfig.host}:{AppConfig.api_port}/v1", flush=True)
    print(f"[st-bridge] 模型名 (Model ID)       : {MODEL_ID}", flush=True)
    print(f"[st-bridge] 沙箱 MCP 本地端口       : http://{AppConfig.host}:{AppConfig.mcp_port}/mcp/<secret>", flush=True)
    print(f"[st-bridge] 网页触发前缀            : {AppConfig.mention_prefix!r}", flush=True)
    print(f"[st-bridge] 单次超时 / 文件清理     : {AppConfig.timeout}s | {clean_desc}", flush=True)
    print(f"[st-bridge] 健康检查                : http://{AppConfig.host}:{AppConfig.api_port}/health", flush=True)
    print("=" * 68, flush=True)

    try:
        api_srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[st-bridge] 正在停止服务并清理状态...", flush=True)
    finally:
        SHUTDOWN_EVT.set()
        release_workers_and_queue(clear_queue=True, reason="server stopped")
        api_srv.server_close()
        mcp_srv.shutdown()
        mcp_srv.server_close()


if __name__ == "__main__":
    main()

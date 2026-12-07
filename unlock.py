#!/usr/bin/env python3
"""One-click cross-platform unlock tool: releases busy workers and clears stale queued tasks."""

import argparse
import json
import os
import sys
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(BASE_DIR, "config")
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")
BRIDGE_TOKEN_FILE = os.path.join(CONFIG_DIR, "bridge.token")

LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _load_defaults() -> tuple[str, str]:
    host, port = "127.0.0.1", 3009
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            s = json.load(fh)
        host = str(s.get("host") or host)
        port = int(s.get("api_port") or port)
    except Exception:
        pass
    token = ""
    try:
        with open(BRIDGE_TOKEN_FILE, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError:
        pass
    token = token or os.environ.get("ST_BRIDGE_TOKEN", "").strip()
    return f"http://{host}:{port}", token


def _get_health(base: str) -> dict:
    req = urllib.request.Request(f"{base}/health", method="GET")
    with LOCAL_OPENER.open(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _print_health(title: str, h: dict):
    print(f"\n=== {title} ===")
    print(f"在线 worker: {h.get('online', 0)} | 空闲可用: {h.get('idle_ready', 0)} | 排队(pending): {h.get('pending', 0)}")
    for w in h.get("workers") or []:
        print(
            f"  - {w.get('id')}: online={w.get('online')} busy={w.get('busy')} "
            f"busy_sec={w.get('busy_seconds')} task={w.get('task_id')} status={w.get('task_status')}"
        )


def main():
    default_url, default_token = _load_defaults()
    parser = argparse.ArgumentParser(description="Unlock busy Chrome bridge workers and clear stale queue")
    parser.add_argument("--url", default=default_url, help=f"Bridge base URL (default: {default_url})")
    parser.add_argument("--worker-id", default="", help="Optional specific worker ID to release")
    parser.add_argument("--keep-queue", action="store_true", help="Release worker only without clearing queue")
    parser.add_argument("--status-only", action="store_true", help="Show health status without unlocking")
    args = parser.parse_args()

    base = args.url.rstrip("/")
    try:
        before = _get_health(base)
    except Exception as exc:
        print(f"[错误] 无法连接本地服务 ({base}): {exc}", file=sys.stderr)
        sys.exit(1)

    _print_health(f"解锁前状态 ({base}/health)", before)
    if args.status_only:
        return

    clear_queue = not args.keep_queue
    payload = {"clear_queue": clear_queue}
    if args.worker_id:
        payload["worker_id"] = args.worker_id

    headers = {"Content-Type": "application/json; charset=utf-8"}
    if default_token:
        headers["Authorization"] = f"Bearer {default_token}"
    req = urllib.request.Request(
        f"{base}/api/worker/release",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with LOCAL_OPENER.open(req, timeout=5) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        print(f"\n[成功] {json.dumps(res, ensure_ascii=False)}")
    except Exception as exc:
        print(f"\n[失败] 解锁请求失败: {exc}", file=sys.stderr)
        sys.exit(1)

    time.sleep(1.0)
    try:
        after = _get_health(base)
        _print_health("1 秒后状态", after)
    except Exception:
        pass


if __name__ == "__main__":
    main()

#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PY="${PYTHON_BIN:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  PY="python"
fi

if [ ! -f "config/bridge.token" ] || [ ! -f "config/mcp.key" ] || [ ! -f "chrome_ext/config.js" ]; then
  "$PY" setup.py
fi

MCP_PORT="$("$PY" -c 'import json; print(json.load(open("config/settings.json", encoding="utf-8")).get("mcp_port", 3007))' 2>/dev/null || echo 3007)"
MCP_KEY="$(tr -d '\r\n ' < config/mcp.key)"

CF_PID=""
cleanup() {
  if [ -n "$CF_PID" ] && kill -0 "$CF_PID" 2>/dev/null; then
    kill "$CF_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

NO_TUNNEL="${NO_TUNNEL:-0}"
for arg in "$@"; do
  if [ "$arg" = "--no-tunnel" ]; then
    NO_TUNNEL=1
  fi
done

CF_BIN="$(command -v cloudflared || true)"
if [ -z "$CF_BIN" ] && [ -x "$ROOT_DIR/bin/cloudflared" ]; then
  CF_BIN="$ROOT_DIR/bin/cloudflared"
fi

if [ "$NO_TUNNEL" != "1" ] && [ -n "$CF_BIN" ]; then
  mkdir -p logs
  TUNNEL_LOG="logs/cloudflared.log"
  : > "$TUNNEL_LOG"
  "$CF_BIN" tunnel --no-autoupdate --url "http://127.0.0.1:${MCP_PORT}" >"$TUNNEL_LOG" 2>&1 &
  CF_PID=$!
  echo "[tunnel] 正在启动 Cloudflare Quick Tunnel (转发 127.0.0.1:${MCP_PORT})..."
  PUBLIC_URL=""
  for _ in $(seq 1 40); do
    PUBLIC_URL="$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' "$TUNNEL_LOG" | head -n 1 || true)"
    if [ -n "$PUBLIC_URL" ]; then
      break
    fi
    sleep 0.5
  done
  if [ -n "$PUBLIC_URL" ]; then
    echo ""
    echo "===================================================================="
    echo "  Gemini DevMode MCP 连接地址（请复制，勿外传）："
    echo "  ${PUBLIC_URL}/mcp/${MCP_KEY}"
    echo "===================================================================="
    echo ""
  else
    echo "[warn] 20 秒内未获取到 trycloudflare 域名，请查看 $TUNNEL_LOG"
  fi
elif [ "$NO_TUNNEL" != "1" ]; then
  echo "[warn] 未检测到 cloudflared，仅启动本地服务。安装后可自动生成 HTTPS MCP 地址："
  echo "       macOS: brew install cloudflared"
fi

exec "$PY" server.py

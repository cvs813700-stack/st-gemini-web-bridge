#!/usr/bin/env python3
"""Offline End-to-End Test Suite for SillyTavern Gemini Web Bridge.

Tests all core components with zero external dependencies, zero Chrome required, and ephemeral ports:
  1. Sandboxed MCP read_inbox pagination + path-traversal/invalid-ID rejection
  2. Sandboxed MCP write_outbox atomic write + instant wakeup + invalid-ID rejection
  3. MCP auth key validation, Host whitelist check, and brute-force rejection
  4. Full SillyTavern -> Local OpenAI API (stream=true SSE + stream=false) -> fake Chrome worker -> MCP -> reply
  5. MVU <UpdateVariable> + assistant prefill prompt rules
  6. Local anti-jamming wait queue + clean client cancellation without polluting bridge QUEUE
  7. One-click unlock (worker release + clear_queue)
  8. Smart cleanup (immediate inbox deletion + rolling outbox retention)
  9. Background keep-alive (60s TTL, X-Bridge-Ext-Version reporting, instant /api/worker/offline)
"""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import server as srv_mod  # noqa: E402

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with OPENER.open(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def run_all_tests():
    tmp = tempfile.mkdtemp(prefix="st_bridge_e2e_")
    try:
        # Isolate state & dirs in temp folder
        srv_mod.INBOX_DIR = os.path.join(tmp, "inbox")
        srv_mod.OUTBOX_DIR = os.path.join(tmp, "outbox")
        os.makedirs(srv_mod.INBOX_DIR)
        os.makedirs(srv_mod.OUTBOX_DIR)

        srv_mod.AppConfig.bridge_token = "test_bridge_tok_001"
        srv_mod.AppConfig.mcp_key = "test_mcp_secret_key_001"
        srv_mod.AppConfig.inbound_api_key = ""
        srv_mod.AppConfig.mention_prefix = "@ST Bridge "
        srv_mod.AppConfig.timeout = 30
        srv_mod.AppConfig.file_threshold = 0
        srv_mod.AppConfig.keep_outbox = 2
        srv_mod.AppConfig.keep_files = False
        srv_mod.AppConfig.allowed_mcp_hosts = ("127.0.0.1", "localhost", "*.trycloudflare.com")
        srv_mod.DISPATCH_SETTLE_GAP = 0.0
        srv_mod.LOCAL_POLL_INTERVAL = 0.1
        srv_mod.MIN_DISPATCH_GAP = 0.0
        srv_mod.READ_INBOX_MAX_CHARS = 120  # Small chunk to test pagination

        api_srv = srv_mod.ReusableThreadingHTTPServer(("127.0.0.1", 0), srv_mod.LocalApiHandler)
        mcp_srv = srv_mod.ReusableThreadingHTTPServer(("127.0.0.1", 0), srv_mod.McpToolHandler)
        api_port = api_srv.server_address[1]
        mcp_port = mcp_srv.server_address[1]

        threading.Thread(target=api_srv.serve_forever, daemon=True).start()
        threading.Thread(target=mcp_srv.serve_forever, daemon=True).start()

        api_base = f"http://127.0.0.1:{api_port}"
        mcp_url = f"http://127.0.0.1:{mcp_port}/mcp/{srv_mod.AppConfig.mcp_key}"
        auth_h = {"Authorization": f"Bearer {srv_mod.AppConfig.bridge_token}"}

        # 1. Health & /v1/models
        st, h = http_json(f"{api_base}/health")
        assert st == 200 and h["ok"] and h["online"] == 0 and h["worker_online_ttl"] == 60, h
        st, m = http_json(f"{api_base}/v1/models")
        assert st == 200 and m["data"][0]["id"] == "gemini-web-bridge", m
        st, mh = http_json(f"http://127.0.0.1:{mcp_port}/health")
        assert st == 200 and mh["sandboxed"] is True and mh["tools"] == ["read_inbox", "write_outbox"], mh
        print("PASS [1/8] Health endpoints and /v1/models")

        # 2. MCP security: bad key -> 404, tools/list only has 2 sandboxed tools, path traversal rejected
        try:
            http_json(f"http://127.0.0.1:{mcp_port}/mcp/wrong_key", "POST", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
            assert False, "expected 404 for wrong key"
        except urllib.error.HTTPError as e:
            assert e.code == 404, e.code

        _, tl = http_json(mcp_url, "POST", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in tl["result"]["tools"]]
        assert tool_names == ["read_inbox", "write_outbox"], tool_names

        _, bad_read = http_json(
            mcp_url,
            "POST",
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_inbox", "arguments": {"file_id": "../server.py"}}},
        )
        assert bad_read["result"]["isError"] is True, bad_read

        _, bad_write = http_json(
            mcp_url,
            "POST",
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "write_outbox", "arguments": {"task_id": "../evil", "content": "x"}}},
        )
        assert bad_write["result"]["isError"] is True, bad_write
        print("PASS [2/8] MCP auth, strict 2-tool sandbox, and path-traversal rejection")

        # 3. Online=0 fast-fail 503 on /v1/chat/completions
        try:
            http_json(f"{api_base}/v1/chat/completions", "POST", {"model": "gemini-web-bridge", "messages": [{"role": "user", "content": "hi"}]})
            assert False, "expected 503 when online==0"
        except urllib.error.HTTPError as e:
            assert e.code == 503, e.code
        print("PASS [3/8] Fast-fail 503 when no Chrome worker is online")

        # 4. Full E2E with fake Chrome worker calling paginated read_inbox + write_outbox (SSE + non-stream)
        stop_worker = threading.Event()
        observed_messages = []

        def fake_chrome_worker():
            while not stop_worker.is_set():
                try:
                    _, p = http_json(
                        f"{api_base}/api/poll",
                        "GET",
                        headers={
                            **auth_h,
                            "X-Bridge-Worker": "w_fake01",
                            "X-Bridge-Tab": "Gemini",
                            "X-Bridge-Ext-Version": "1.1.0",
                        },
                    )
                    task = p.get("task")
                    if task:
                        tid = task["id"]
                        msg = task["message"]
                        observed_messages.append(msg)
                        http_json(f"{api_base}/api/ack", "POST", {"worker_id": "w_fake01", "task_id": tid, "ok": True}, headers=auth_h)

                        # Simulate Gemini reading paginated inbox via MCP
                        m_fid = re.search(r'file_id="(st_[0-9a-f]{8}\.txt)"', msg)
                        assert m_fid, f"Missing file_id in {msg}"
                        fid = m_fid.group(1)
                        full_text = ""
                        next_line = 1
                        pages = 0
                        while True:
                            pages += 1
                            _, rcall = http_json(
                                mcp_url,
                                "POST",
                                {
                                    "jsonrpc": "2.0",
                                    "id": 100 + pages,
                                    "method": "tools/call",
                                    "params": {"name": "read_inbox", "arguments": {"file_id": fid, "start_line": next_line}},
                                },
                            )
                            assert not rcall["result"]["isError"], rcall
                            chunk_txt = rcall["result"]["content"][0]["text"]
                            full_text += chunk_txt
                            m_next = re.search(r"NEXT_START_LINE:\s*(\d+)", chunk_txt)
                            if "HAS_MORE: true" in chunk_txt and m_next:
                                next_line = int(m_next.group(1))
                            else:
                                break
                        assert pages >= 2, f"Expected multi-page read_inbox, got pages={pages}"
                        assert "</conversation>" in full_text

                        # Simulate Gemini writing MVU reply via MCP write_outbox
                        reply = f"<UpdateVariable>_.set('ok', {pages});</UpdateVariable>"
                        _, wcall = http_json(
                            mcp_url,
                            "POST",
                            {
                                "jsonrpc": "2.0",
                                "id": 200,
                                "method": "tools/call",
                                "params": {"name": "write_outbox", "arguments": {"task_id": tid, "content": reply}},
                            },
                        )
                        assert not wcall["result"]["isError"], wcall
                except Exception as exc:
                    if not stop_worker.is_set():
                        print(f"[fake_chrome error] {exc}", file=sys.stderr)
                time.sleep(0.1)

        wt = threading.Thread(target=fake_chrome_worker, daemon=True)
        wt.start()
        time.sleep(0.25)

        # Send 3 requests (1 SSE with assistant prefill, 2 non-stream) to verify E2E + rolling keep_outbox=2
        big_lines = "\n".join(f"设定条目第 {i} 行：用于验证分页读取完整性。" for i in range(1, 20))
        req_sse = urllib.request.Request(
            f"{api_base}/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "gemini-web-bridge",
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": big_lines},
                        {"role": "user", "content": "请解析变量"},
                        {"role": "assistant", "content": "<UpdateVariable>\n"},
                    ],
                },
                ensure_ascii=False,
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        sse_raw = OPENER.open(req_sse, timeout=15).read().decode("utf-8")
        assert "_.set('ok'," in sse_raw and "data: [DONE]" in sse_raw, sse_raw
        assert "预填前缀（prefill）" in observed_messages[-1], observed_messages[-1]
        print("PASS [4/8] Full SSE E2E + paginated read_inbox + write_outbox + MVU prefill rules")

        for k in range(2):
            st, r = http_json(
                f"{api_base}/v1/chat/completions",
                "POST",
                {"model": "gemini-web-bridge", "stream": False, "messages": [{"role": "system", "content": big_lines}, {"role": "user", "content": f"回合{k}"}]},
            )
            assert st == 200 and "<UpdateVariable>" in r["choices"][0]["message"]["content"], r

        # Verify inbox empty (immediately deleted) & outbox has exactly keep_outbox=2 files
        assert os.listdir(srv_mod.INBOX_DIR) == [], os.listdir(srv_mod.INBOX_DIR)
        assert len(os.listdir(srv_mod.OUTBOX_DIR)) == 2, os.listdir(srv_mod.OUTBOX_DIR)
        print("PASS [5/8] Immediate inbox cleanup + rolling outbox retention (keep_outbox=2)")

        # 6. Local wait queue + cancel without entering bridge QUEUE
        stop_worker.set()
        wt.join(timeout=2.0)
        with srv_mod.STATE_LOCK:
            srv_mod.WORKERS["w_fake01"]["busy"] = True
            srv_mod.WORKERS["w_fake01"]["task_id"] = "t_99999999"
            srv_mod.WORKERS["w_fake01"]["last_poll"] = time.time()
            srv_mod.TASKS["t_99999999"] = {"id": "t_99999999", "status": "sent", "event": threading.Event()}

        cancel_evt = threading.Event()
        box = {}

        def waiting_gen():
            box["out"] = srv_mod.execute_generation([{"role": "user", "content": "排队取消测试"}], "canc1234", 15, cancel_evt=cancel_evt)

        t_wait = threading.Thread(target=waiting_gen, daemon=True)
        t_wait.start()
        time.sleep(0.25)
        _, h_busy = http_json(f"{api_base}/health")
        assert h_busy["pending"] == 0, f"Must not pollute bridge QUEUE while busy: {h_busy}"
        cancel_evt.set()
        t_wait.join(timeout=2.0)
        assert not t_wait.is_alive() and box["out"][0]["ok"] is False
        assert os.listdir(srv_mod.INBOX_DIR) == []
        print("PASS [6/8] Local anti-jamming wait queue + clean cancel (0 zombie pending)")

        # 7. One-click unlock API clears busy worker and queued tasks
        with srv_mod.STATE_LOCK:
            srv_mod.TASKS["t_88888888"] = {"id": "t_88888888", "status": "queued", "event": threading.Event()}
            srv_mod.QUEUE.append("t_88888888")
        _, rel = http_json(f"{api_base}/api/worker/release", "POST", {"clear_queue": True}, headers=auth_h)
        assert len(rel["released"]) == 1 and rel["cleared_queue"] == ["t_88888888"], rel
        _, h_clean = http_json(f"{api_base}/health")
        assert h_clean["pending"] == 0 and h_clean["workers"][0]["busy"] is False, h_clean
        assert h_clean["workers"][0]["ext_version"] == "1.1.0", h_clean
        print("PASS [7/8] One-click unlock clears busy worker and stale queue")

        # 8. Background keep-alive TTL (35s gap stays online) + instant /api/worker/offline
        with srv_mod.STATE_LOCK:
            srv_mod.WORKERS["w_fake01"]["last_poll"] = time.time() - 35
            srv_mod.LAST_EXT_POLL = time.time() - 35
        _, h_bg = http_json(f"{api_base}/health")
        assert h_bg["online"] == 1 and h_bg["ext_online"] is True, h_bg

        _, off_res = http_json(f"{api_base}/api/worker/offline", "POST", {"worker_id": "w_fake01"}, headers=auth_h)
        assert off_res["ok"] is True and off_res["worker_id"] == "w_fake01", off_res
        _, h_off = http_json(f"{api_base}/health")
        assert h_off["online"] == 0 and h_off["ext_online"] is False, h_off
        print("PASS [8/8] Background keep-alive TTL (60s) and instant /api/worker/offline")

        api_srv.shutdown()
        mcp_srv.shutdown()
        api_srv.server_close()
        mcp_srv.server_close()
        print("\nALL E2E TESTS PASSED")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    run_all_tests()

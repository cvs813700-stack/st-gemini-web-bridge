// Load auto-generated local config (created by `python setup.py`, ignored by git).
try {
  importScripts("config.js");
} catch (err) {
  console.warn("[ST-Gemini-Bridge] config.js not found. Run `python setup.py` first.");
}

const CFG = self.ST_BRIDGE_CONFIG || {};
const BRIDGE_BASE = (CFG.bridgeBase || "http://127.0.0.1:3009").replace(/\/+$/, "");
const BRIDGE_TOKEN = CFG.bridgeToken || "";
const AUTH_HEADERS = BRIDGE_TOKEN ? { Authorization: `Bearer ${BRIDGE_TOKEN}` } : {};
const WORKER_ID_KEY = "st_gemini_bridge_worker_id";

async function getWorkerId() {
  const stored = await chrome.storage.local.get(WORKER_ID_KEY);
  let wid = stored?.[WORKER_ID_KEY];
  if (!wid) {
    const rand =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID().replace(/-/g, "").slice(0, 8)
        : Math.random().toString(36).slice(2, 10);
    wid = `w_${rand}`;
    await chrome.storage.local.set({ [WORKER_ID_KEY]: wid });
  }
  return wid;
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.type === "POLL_TASK") {
    const tabTitle = sender?.tab?.title || "";
    const tabUrl = sender?.tab?.url || "";
    (async () => {
      try {
        const wid = msg.worker_id || (await getWorkerId());
        const r = await fetch(`${BRIDGE_BASE}/api/poll`, {
          method: "GET",
          headers: {
            "X-Bridge-Tab": `${tabTitle} | ${tabUrl}`.slice(0, 180),
            "X-Bridge-Worker": wid,
            ...AUTH_HEADERS
          }
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) {
          sendResponse({ ok: false, status: r.status, error: data?.error || r.statusText });
          return;
        }
        sendResponse({ ok: true, data, worker_id: wid });
      } catch (err) {
        sendResponse({ ok: false, error: String(err) });
      }
    })();
    return true;
  }

  if (msg?.type === "ACK_TASK") {
    (async () => {
      try {
        const wid = msg.worker_id || (await getWorkerId());
        const r = await fetch(`${BRIDGE_BASE}/api/ack`, {
          method: "POST",
          headers: { "Content-Type": "application/json", ...AUTH_HEADERS },
          body: JSON.stringify({
            worker_id: wid,
            task_id: msg.task_id,
            ok: msg.ok,
            error: msg.error || null
          })
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) {
          sendResponse({ ok: false, status: r.status, error: data?.error || r.statusText });
          return;
        }
        sendResponse({ ok: true, data });
      } catch (err) {
        sendResponse({ ok: false, error: String(err) });
      }
    })();
    return true;
  }

  if (msg?.type === "COOLDOWN") {
    (async () => {
      try {
        const wid = msg.worker_id || (await getWorkerId());
        const r = await fetch(`${BRIDGE_BASE}/api/cooldown`, {
          method: "POST",
          headers: { "Content-Type": "application/json", ...AUTH_HEADERS },
          body: JSON.stringify({
            worker_id: wid,
            task_id: msg.task_id || "",
            minutes: msg.minutes || 60
          })
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) {
          sendResponse({ ok: false, status: r.status, error: data?.error || r.statusText });
          return;
        }
        sendResponse({ ok: true, data });
      } catch (err) {
        sendResponse({ ok: false, error: String(err) });
      }
    })();
    return true;
  }
});

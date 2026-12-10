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
const ACTIVE_WORKERS_KEY = "st_gemini_bridge_active_workers";
const ALARM_NAME = "st_gemini_bridge_keepalive";
const POLL_INTERVAL_MS = 1500;
const EXT_VERSION = "1.1.0";

const SESSION_STORE = chrome.storage.session || chrome.storage.local;

let activeWorkers = {}; // { [tabIdStr]: { tabId: number, worker_id: string } }
let workersLoaded = false;
let pollTimer = null;
let pollingNow = false;
const inFlightTabs = new Set(); // tabId currently typing & clicking send

function safeChromeCall(fn) {
  try {
    const res = fn();
    if (res && typeof res.catch === "function") {
      res.catch(() => {});
    }
  } catch {
    /* ignore */
  }
}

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

async function loadActiveWorkers(force = false) {
  if (workersLoaded && !force) return activeWorkers;
  try {
    const stored = await SESSION_STORE.get(ACTIVE_WORKERS_KEY);
    const map = stored?.[ACTIVE_WORKERS_KEY];
    activeWorkers = map && typeof map === "object" ? { ...map } : {};
  } catch {
    activeWorkers = {};
  }
  workersLoaded = true;
  return activeWorkers;
}

async function saveActiveWorkers() {
  try {
    await SESSION_STORE.set({ [ACTIVE_WORKERS_KEY]: activeWorkers });
  } catch {
    /* ignore */
  }
}

function isGeminiUrl(url) {
  return typeof url === "string" && url.startsWith("https://gemini.google.com/");
}

function protectTabFromDiscard(tabId) {
  if (!chrome.tabs || typeof chrome.tabs.update !== "function") return;
  safeChromeCall(() => chrome.tabs.update(tabId, { autoDiscardable: false }));
}

async function notifyWorkerOffline(workerId) {
  if (!workerId) return;
  try {
    await fetch(`${BRIDGE_BASE}/api/worker/offline`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...AUTH_HEADERS },
      body: JSON.stringify({ worker_id: workerId })
    });
  } catch {
    /* bridge may be down */
  }
}

async function postAck(workerId, taskId, ok, error) {
  try {
    await fetch(`${BRIDGE_BASE}/api/ack`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...AUTH_HEADERS },
      body: JSON.stringify({
        worker_id: workerId,
        task_id: taskId,
        ok: Boolean(ok),
        error: error || null
      })
    });
  } catch {
    /* ignore */
  }
}

function pushToTab(tabId, payload) {
  safeChromeCall(() => chrome.tabs.sendMessage(tabId, payload));
}

async function syncKeepAliveState() {
  const hasWorkers = Object.keys(activeWorkers).length > 0;
  if (hasWorkers) {
    if (chrome.alarms) {
      safeChromeCall(() => chrome.alarms.create(ALARM_NAME, { periodInMinutes: 0.5 }));
    }
    scheduleNextPoll(POLL_INTERVAL_MS);
  } else {
    if (chrome.alarms) {
      safeChromeCall(() => chrome.alarms.clear(ALARM_NAME));
    }
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }
}

function scheduleNextPoll(delayMs = POLL_INTERVAL_MS) {
  if (pollTimer !== null) return;
  if (Object.keys(activeWorkers).length === 0) return;
  pollTimer = setTimeout(async () => {
    pollTimer = null;
    await pollAllWorkers();
    if (Object.keys(activeWorkers).length > 0) {
      scheduleNextPoll(POLL_INTERVAL_MS);
    }
  }, delayMs);
}

async function dispatchTaskToTab(tabId, workerId, task) {
  if (inFlightTabs.has(tabId)) return;
  inFlightTabs.add(tabId);

  try {
    const resp = await chrome.tabs.sendMessage(tabId, {
      type: "EXECUTE_TASK",
      worker_id: workerId,
      task
    });
    if (resp && resp.ok) {
      await postAck(workerId, task.id, true, null);
    } else {
      const errMsg = resp?.error || "页面内容脚本未确认发送成功";
      await postAck(workerId, task.id, false, errMsg);
    }
  } catch (err) {
    await postAck(workerId, task.id, false, `无法联系 Gemini 标签页: ${String(err?.message || err)}`);
  } finally {
    inFlightTabs.delete(tabId);
    pushToTab(tabId, {
      type: "STATUS_UPDATE",
      ok: true,
      worker_id: workerId
    });
  }
}

async function pollSingleWorker(tabId, entry) {
  let tab;
  try {
    tab = await chrome.tabs.get(tabId);
  } catch {
    delete activeWorkers[String(tabId)];
    await saveActiveWorkers();
    await notifyWorkerOffline(entry.worker_id);
    return;
  }

  if (!tab || !isGeminiUrl(tab.url)) {
    delete activeWorkers[String(tabId)];
    await saveActiveWorkers();
    await notifyWorkerOffline(entry.worker_id);
    return;
  }

  if (tab.autoDiscardable !== false) {
    protectTabFromDiscard(tabId);
  }

  if (tab.discarded) {
    return;
  }

  const tabTitle = tab.title || "";
  const tabUrl = tab.url || "";
  const wid = entry.worker_id;

  try {
    const r = await fetch(`${BRIDGE_BASE}/api/poll`, {
      method: "GET",
      headers: {
        "X-Bridge-Tab": `${tabTitle} | ${tabUrl}`.slice(0, 180),
        "X-Bridge-Worker": wid,
        "X-Bridge-Ext-Version": EXT_VERSION,
        ...AUTH_HEADERS
      }
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      pushToTab(tabId, {
        type: "STATUS_UPDATE",
        ok: false,
        status: r.status,
        error: data?.error || r.statusText,
        worker_id: wid
      });
      return;
    }

    pushToTab(tabId, {
      type: "STATUS_UPDATE",
      ok: true,
      data,
      worker_id: wid
    });

    // While the worker is busy in the background, periodically nudge the tab
    // to sweep any newly enabled tool-confirmation buttons.
    if (data?.busy) {
      pushToTab(tabId, { type: "SWEEP_APPROVE" });
    }

    if (data?.task && !inFlightTabs.has(tabId)) {
      dispatchTaskToTab(tabId, wid, data.task);
    }
  } catch (err) {
    pushToTab(tabId, {
      type: "STATUS_UPDATE",
      ok: false,
      error: String(err),
      worker_id: wid
    });
  }
}

async function pollAllWorkers() {
  if (pollingNow) return;
  pollingNow = true;
  try {
    await loadActiveWorkers();
    const entries = Object.entries(activeWorkers);
    if (entries.length === 0) {
      await syncKeepAliveState();
      return;
    }
    await Promise.all(entries.map(([tabIdStr, entry]) => pollSingleWorker(Number(tabIdStr), entry)));
  } finally {
    pollingNow = false;
  }
}

async function registerWorkerTab(tabId, workerId) {
  if (typeof tabId !== "number" || tabId < 0) return;
  await loadActiveWorkers();
  const wid = workerId || (await getWorkerId());
  activeWorkers[String(tabId)] = { tabId, worker_id: wid };
  await saveActiveWorkers();
  protectTabFromDiscard(tabId);
  await syncKeepAliveState();
  pollAllWorkers();
  return wid;
}

async function unregisterWorkerTab(tabId, workerId) {
  await loadActiveWorkers();
  const key = String(tabId);
  const existing = activeWorkers[key];
  const wid = workerId || existing?.worker_id;
  if (existing) {
    delete activeWorkers[key];
    await saveActiveWorkers();
  }
  await notifyWorkerOffline(wid);
  await syncKeepAliveState();
}

chrome.tabs.onRemoved.addListener((tabId) => {
  unregisterWorkerTab(tabId, null).catch(() => {});
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.url && !isGeminiUrl(changeInfo.url)) {
    unregisterWorkerTab(tabId, null).catch(() => {});
  }
});

if (chrome.alarms) {
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm?.name !== ALARM_NAME) return;
    (async () => {
      await loadActiveWorkers(true);
      await pollAllWorkers();
      await syncKeepAliveState();
    })();
  });
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const tabId = sender?.tab?.id;

  if (msg?.type === "BG_SLEEP") {
    const ms = Math.min(Math.max(Number(msg.ms) || 50, 10), 10000);
    setTimeout(() => sendResponse({ ok: true }), ms);
    return true;
  }

  if (msg?.type === "REGISTER_WORKER") {
    (async () => {
      try {
        const wid = await registerWorkerTab(tabId, msg.worker_id);
        sendResponse({ ok: true, worker_id: wid });
      } catch (err) {
        sendResponse({ ok: false, error: String(err) });
      }
    })();
    return true;
  }

  if (msg?.type === "UNREGISTER_WORKER") {
    (async () => {
      try {
        await unregisterWorkerTab(tabId, msg.worker_id);
        sendResponse({ ok: true });
      } catch (err) {
        sendResponse({ ok: false, error: String(err) });
      }
    })();
    return true;
  }

  if (msg?.type === "KEEPALIVE_PING") {
    (async () => {
      try {
        if (typeof tabId === "number" && msg.enabled) {
          await loadActiveWorkers();
          if (!activeWorkers[String(tabId)]) {
            await registerWorkerTab(tabId, msg.worker_id);
          } else {
            protectTabFromDiscard(tabId);
            await syncKeepAliveState();
          }
        }
        sendResponse({ ok: true });
      } catch (err) {
        sendResponse({ ok: false, error: String(err) });
      }
    })();
    return true;
  }

  // Backward-compatible legacy POLL_TASK / ACK_TASK handlers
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
            "X-Bridge-Ext-Version": EXT_VERSION,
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

// Restore polling immediately when the service worker wakes up.
(async () => {
  await loadActiveWorkers(true);
  if (Object.keys(activeWorkers).length > 0) {
    await syncKeepAliveState();
    await pollAllWorkers();
  }
})();

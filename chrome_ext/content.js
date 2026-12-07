(() => {
  const STORAGE_KEY = "st_gemini_bridge_enabled";
  let enabled = sessionStorage.getItem(STORAGE_KEY) === "1";
  let busy = false;
  let lastStatus = "idle"; // idle | connected | offline | cooldown | authfail
  let workerShortId = "";
  let cooldownRemaining = 0;

  // Per-tab worker ID via sessionStorage so multiple tabs in the same Chrome profile
  // can operate as independent workers in the pool.
  const TAB_WORKER_KEY = "st_gemini_bridge_tab_worker";
  const tabWorkerId = (() => {
    let id = sessionStorage.getItem(TAB_WORKER_KEY);
    if (!id) {
      const rand =
        typeof crypto !== "undefined" && crypto.randomUUID
          ? crypto.randomUUID().replace(/-/g, "").slice(0, 8)
          : Math.random().toString(36).slice(2, 10);
      id = `w_${rand}`;
      sessionStorage.setItem(TAB_WORKER_KEY, id);
    }
    return id;
  })();

  let activeObserver = null;
  let activeObserverTimer = null;

  // --- Auto-Allow: automatically confirm MCP tool call cards ---
  const AUTO_ALLOW_KEY = "st_gemini_bridge_auto_allow";
  let autoAllowEnabled = sessionStorage.getItem(AUTO_ALLOW_KEY) !== "0"; // enabled by default
  let autoAllowObserver = null;
  const clickedAllowNodes = new WeakSet();
  const APPROVE_WORDS = [
    "allow", "allow once", "always allow", "run", "confirm", "approve", "continue",
    "允许", "始终允许", "运行", "确认", "批准", "继续", "执行"
  ];
  const DENY_WORDS = [
    "don't", "dont", "do not", "disallow", "deny", "cancel", "reject", "stop", "never",
    "不", "取消", "拒绝", "停止", "禁用", "否"
  ];

  // Precision rate-limit phrases (avoid bare "limit"/"quota" which cause false positives in prose).
  const LIMIT_KEYWORDS_EN = [
    "reached your limit",
    "you have reached",
    "usage limit",
    "rate limit exceeded",
    "too many requests",
    "quota exceeded",
    "daily limit",
    "upgrade to pro",
    "out of credits"
  ];
  const LIMIT_KEYWORDS_ZH = [
    "已达到上限", "已达上限", "超出额度", "额度已用尽",
    "请求过于频繁", "配额已用完", "用量已达上限"
  ];
  const LIMIT_TEXT_MAXLEN = 260;

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function findInputBox() {
    const selectors = [
      'rich-textarea .ql-editor[contenteditable="true"]',
      'div.ql-editor[contenteditable="true"]',
      '[role="textbox"][contenteditable="true"]',
      'textarea[aria-label]',
      'textarea'
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el && el.offsetParent !== null) return el;
    }
    return null;
  }

  function findSendButton() {
    const selectors = [
      'button.send-button:not([disabled])',
      '.send-button-container button:not([disabled])',
      'button[aria-label*="Send"]:not([disabled])',
      'button[aria-label*="发送"]:not([disabled])',
      'button[aria-label*="傳送"]:not([disabled])',
      'button[aria-label*="Submit"]:not([disabled])'
    ];
    for (const sel of selectors) {
      const btn = document.querySelector(sel);
      if (btn && btn.offsetParent !== null && btn.getAttribute("aria-disabled") !== "true") {
        return btn;
      }
    }
    return null;
  }

  async function sendPromptToPage(text) {
    const input = findInputBox();
    if (!input) {
      throw new Error("未在当前页面找到输入框，请确认处于 Gemini 对话页");
    }

    input.focus();
    await sleep(80);

    if (input.tagName === "TEXTAREA" || input.tagName === "INPUT") {
      const setter = Object.getOwnPropertyDescriptor(
        window.HTMLTextAreaElement.prototype,
        "value"
      )?.set;
      if (setter) setter.call(input, text);
      else input.value = text;
      input.dispatchEvent(new Event("input", { bubbles: true }));
    } else {
      document.execCommand("selectAll", false, null);
      const inserted = document.execCommand("insertText", false, text);
      if (!inserted || !input.innerText.trim()) {
        input.innerText = text;
        input.dispatchEvent(
          new InputEvent("input", {
            bubbles: true,
            inputType: "insertText",
            data: text
          })
        );
      }
    }

    let btn = null;
    for (let i = 0; i < 12; i++) {
      await sleep(120);
      btn = findSendButton();
      if (btn) break;
    }

    if (btn) {
      btn.click();
    } else {
      input.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          code: "Enter",
          keyCode: 13,
          which: 13,
          bubbles: true
        })
      );
    }
  }

  // Floating status pill
  const badge = document.createElement("button");
  badge.id = "st-gemini-bridge-pill";
  Object.assign(badge.style, {
    position: "fixed",
    right: "18px",
    bottom: "18px",
    zIndex: "2147483647",
    padding: "6px 12px",
    borderRadius: "999px",
    border: "1px solid rgba(255,255,255,0.2)",
    fontSize: "12px",
    fontFamily: "system-ui, -apple-system, sans-serif",
    cursor: "pointer",
    boxShadow: "0 4px 14px rgba(0,0,0,0.25)",
    transition: "all 0.15s ease",
    color: "#fff"
  });

  function renderBadge() {
    const tag = workerShortId ? `[${workerShortId}]` : "";
    if (!enabled) {
      badge.style.background = "rgba(45, 45, 52, 0.85)";
      badge.textContent = `ST Bridge${tag}: 关闭（点击开启）`;
    } else if (lastStatus === "authfail") {
      badge.style.background = "rgba(150, 30, 90, 0.95)";
      badge.textContent = `ST Bridge${tag}: 鉴权失败(401) 请运行 setup.py`;
    } else if (lastStatus === "offline") {
      badge.style.background = "rgba(180, 60, 40, 0.9)";
      badge.textContent = `ST Bridge${tag}: 本地服务未启动`;
    } else if (lastStatus === "cooldown") {
      badge.style.background = "rgba(180, 115, 20, 0.92)";
      const mins = Math.max(1, Math.ceil(cooldownRemaining / 60));
      badge.textContent = `ST Bridge${tag}: 冷却中(${mins}m)`;
    } else {
      badge.style.background = "rgba(22, 130, 75, 0.92)";
      const aa = autoAllowEnabled ? "·自动批准" : "";
      badge.textContent = busy
        ? `ST Bridge${tag}: 正在派发...${aa}`
        : `ST Bridge${tag}: 接单中${aa}`;
    }
  }

  badge.addEventListener("click", (ev) => {
    // Shift+Click: toggle auto-allow tool cards; Click: toggle bridge on/off.
    if (ev && ev.shiftKey) {
      autoAllowEnabled = !autoAllowEnabled;
      sessionStorage.setItem(AUTO_ALLOW_KEY, autoAllowEnabled ? "1" : "0");
      renderBadge();
      if (autoAllowEnabled) clickApproveButtonsIn(document);
      return;
    }
    enabled = !enabled;
    sessionStorage.setItem(STORAGE_KEY, enabled ? "1" : "0");
    if (!enabled) lastStatus = "idle";
    renderBadge();
    if (enabled && autoAllowEnabled) clickApproveButtonsIn(document);
  });

  document.body.appendChild(badge);
  renderBadge();

  function matchesLimitText(rawText, sentMessage) {
    if (!rawText) return false;
    const text = rawText.trim();
    if (!text || text.length > LIMIT_TEXT_MAXLEN) return false;
    if (sentMessage && text.length >= 6 && sentMessage.includes(text)) return false;
    const lower = text.toLowerCase();
    for (const kw of LIMIT_KEYWORDS_EN) {
      if (lower.includes(kw)) return true;
    }
    for (const kw of LIMIT_KEYWORDS_ZH) {
      if (text.includes(kw)) return true;
    }
    return false;
  }

  function isIgnoredNode(node) {
    if (!node) return true;
    if (node === badge || badge.contains(node)) return true;
    const el = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    if (!el) return false;
    if (
      el.closest &&
      el.closest(
        "#st-gemini-bridge-pill, rich-textarea, [contenteditable='true'], " +
          "model-response, message-content, .model-response-text, .markdown, user-query, " +
          "[class*='response-container'], [class*='message-content']"
      )
    ) {
      return true;
    }
    return false;
  }

  function looksLikeApproveButton(el) {
    if (!el || el.tagName !== "BUTTON") return false;
    if (el.disabled || el.getAttribute("aria-disabled") === "true") return false;
    if (el.offsetParent === null) return false;
    if (el.id === "st-gemini-bridge-pill") return false;
    const label = (
      (el.getAttribute("aria-label") || "") +
      " " +
      (el.innerText || el.textContent || "")
    )
      .trim()
      .toLowerCase();
    if (!label) return false;
    if (DENY_WORDS.some((w) => label.includes(w))) return false;
    const hasApprove = APPROVE_WORDS.some((w) => {
      if (/^[\x00-\x7F]+$/.test(w)) {
        return new RegExp("\\b" + w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\b").test(label);
      }
      return label.includes(w);
    });
    if (!hasApprove) return false;
    return label.length <= 24;
  }

  function clickApproveButtonsIn(root) {
    if (!autoAllowEnabled || !enabled) return;
    let candidates = [];
    if (root && root.matches && root.tagName === "BUTTON") {
      candidates.push(root);
    }
    if (root && root.querySelectorAll) {
      candidates = candidates.concat(Array.from(root.querySelectorAll("button")));
    } else if (!root) {
      candidates = Array.from(document.querySelectorAll("button"));
    }
    for (const btn of candidates) {
      if (clickedAllowNodes.has(btn)) continue;
      if (!looksLikeApproveButton(btn)) continue;
      const ctx = btn.closest(
        "model-tool-call, [data-tool-call], [class*='tool-call'], [class*='function-call'], mcp-tool-call"
      );
      if (!ctx) continue;
      try {
        clickedAllowNodes.add(btn);
        btn.click();
      } catch {
        /* ignore */
      }
    }
  }

  function startAutoAllowWatcher() {
    if (autoAllowObserver) return;
    autoAllowObserver = new MutationObserver((mutations) => {
      if (!autoAllowEnabled || !enabled) return;
      for (const m of mutations) {
        if (m.type === "childList" && m.addedNodes.length) {
          for (const n of m.addedNodes) {
            if (n.nodeType !== Node.ELEMENT_NODE) continue;
            clickApproveButtonsIn(n);
          }
        }
      }
    });
    autoAllowObserver.observe(document.body, { childList: true, subtree: true });
    clickApproveButtonsIn(document);
  }

  function startRateLimitWatcher(taskId, sentMessage) {
    if (activeObserver) {
      activeObserver.disconnect();
      activeObserver = null;
    }
    if (activeObserverTimer) {
      clearTimeout(activeObserverTimer);
      activeObserverTimer = null;
    }

    let reported = false;
    const stop = () => {
      if (activeObserver) {
        activeObserver.disconnect();
        activeObserver = null;
      }
      if (activeObserverTimer) {
        clearTimeout(activeObserverTimer);
        activeObserverTimer = null;
      }
    };

    activeObserver = new MutationObserver((mutations) => {
      if (reported) return;
      for (const m of mutations) {
        if (isIgnoredNode(m.target)) continue;
        if (m.type === "characterData") {
          if (matchesLimitText(m.target.textContent, sentMessage)) {
            reported = true;
            break;
          }
        } else if (m.type === "childList" && m.addedNodes.length > 0) {
          for (const n of m.addedNodes) {
            if (isIgnoredNode(n)) continue;
            if (matchesLimitText(n.textContent, sentMessage)) {
              reported = true;
              break;
            }
          }
        }
        if (reported) break;
      }

      if (reported) {
        stop();
        lastStatus = "cooldown";
        cooldownRemaining = 3600;
        renderBadge();
        chrome.runtime
          .sendMessage({
            type: "COOLDOWN",
            worker_id: tabWorkerId,
            task_id: taskId,
            minutes: 60
          })
          .catch(() => {});
      }
    });

    activeObserver.observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true
    });
    activeObserverTimer = setTimeout(stop, 20000);
  }

  async function pollOnce() {
    if (!enabled || busy) return;
    try {
      const resp = await chrome.runtime.sendMessage({ type: "POLL_TASK", worker_id: tabWorkerId });
      if (!resp || !resp.ok) {
        lastStatus = resp?.status === 401 ? "authfail" : "offline";
        renderBadge();
        return;
      }
      const wid = resp.worker_id || resp.data?.worker_id || "";
      if (wid) workerShortId = wid.slice(0, 6);
      cooldownRemaining = Number(resp.data?.cooldown_remaining || 0);
      lastStatus = cooldownRemaining > 0 ? "cooldown" : "connected";

      const task = resp.data?.task;
      if (!task) {
        renderBadge();
        return;
      }

      busy = true;
      renderBadge();
      try {
        await sendPromptToPage(task.message);
        await chrome.runtime.sendMessage({
          type: "ACK_TASK",
          worker_id: tabWorkerId,
          task_id: task.id,
          ok: true
        });
        startRateLimitWatcher(task.id, task.message);
      } catch (err) {
        await chrome.runtime.sendMessage({
          type: "ACK_TASK",
          worker_id: tabWorkerId,
          task_id: task.id,
          ok: false,
          error: String(err?.message || err)
        });
      } finally {
        busy = false;
        renderBadge();
      }
    } catch {
      lastStatus = "offline";
      renderBadge();
    }
  }

  setInterval(pollOnce, 1200);
  startAutoAllowWatcher();
})();

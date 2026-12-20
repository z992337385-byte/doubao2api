(() => {
  "use strict";

  const state = {
    activeTab: localStorage.getItem("db2api_tab") || "account",
    theme: localStorage.getItem("db2api_theme") || "light",
    adminToken: sessionStorage.getItem("db2api_admin_token") || "",
    revealApiKey: false,
    overview: null,
    accountData: null,
    models: [],
    defaultImageModel: "seedream-5.5",
    logSeq: 0,
    allLogs: [],
    logStream: null,
    activeSnippet: "client",
    chatHistory: [],
    drawing: false,
    chatting: false,
    drawAbort: null,
    chatAbort: null,
    adminPasswordSet: false,
    clearAdminPassword: false,
    pollTimer: null,
    updateInfo: null,
    checkingUpdate: false,
    recentById: {},
    detailPromptText: "",
    lastAccountSig: "",
    lastRequestsSig: "",
  };

  const $ = (id) => document.getElementById(id);

  function hasSelectionInside(el) {
    if (!el) return false;
    const sel = window.getSelection ? window.getSelection() : null;
    if (!sel || sel.isCollapsed || !sel.toString()) return false;
    const anchor = sel.anchorNode;
    const focus = sel.focusNode;
    return (anchor && el.contains(anchor)) || (focus && el.contains(focus));
  }

  function maskSecret(secret) {
    if (!secret) return "";
    if (secret.length <= 10) return "****";
    return `${secret.slice(0, 6)}****${secret.slice(-4)}`;
  }

  function mimeToExt(mime) {
    if (mime === "image/webp") return "webp";
    if (mime === "image/jpeg") return "jpg";
    if (mime === "image/gif") return "gif";
    return "png";
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtTime(ts) {
    if (!ts) return "-";
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtDuration(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ${s % 60}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
  }

  function toast(msg, kind = "ok") {
    const stack = $("toast-stack");
    const existing = Array.from(stack.children).find(
      (node) => node.dataset.msg === String(msg) && node.dataset.kind === kind
    );
    if (existing) {
      if (existing._hideTimer) clearTimeout(existing._hideTimer);
      existing.style.opacity = "1";
      existing._hideTimer = setTimeout(() => {
        existing.style.opacity = "0";
        setTimeout(() => existing.remove(), 220);
      }, 3400);
      return;
    }
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.dataset.msg = String(msg);
    el.dataset.kind = kind;
    el.textContent = msg;
    stack.appendChild(el);
    el._hideTimer = setTimeout(() => {
      el.style.opacity = "0";
      setTimeout(() => el.remove(), 220);
    }, 3400);
  }

  async function copyText(text, label = "已复制到剪贴板") {
    try {
      await navigator.clipboard.writeText(text);
      toast(label, "ok");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast(label, "ok");
    }
  }

  async function api(path, opts = {}) {
    const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    if (path.startsWith("/api/admin/") && state.adminToken && !headers["X-Admin-Token"]) {
      headers["X-Admin-Token"] = state.adminToken;
    }
    const init = { ...opts, headers };
    const resp = await fetch(path, init);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      if (path.startsWith("/api/admin/") && (resp.status === 401 || resp.status === 403)) {
        const modal = $("modal-admin-auth");
        if (modal) modal.classList.add("open");
      }
      throw new Error(data.detail || (data.error && data.error.message) || `HTTP ${resp.status}`);
    }
    return data;
  }

  // ---------------- Theme & Navigation ----------------

  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    localStorage.setItem("db2api_theme", state.theme);
  }

  function switchTab(tab) {
    state.activeTab = tab;
    localStorage.setItem("db2api_tab", tab);
    document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    });
    document.querySelectorAll(".view-pane").forEach((pane) => {
      pane.classList.toggle("active", pane.id === `view-${tab}`);
    });
    refreshCurrentTab();
  }

  function refreshCurrentTab() {
    if (state.activeTab !== "logs") {
      disconnectLogStream();
    }
    switch (state.activeTab) {
      case "logs":
        pollLogs(false);
        break;
      case "account":
        loadAccount(true);
        break;
      case "access":
        if (!state.models.length) loadModels().then(renderAccess);
        else renderAccess();
        break;
      case "models":
        loadModels();
        break;
      case "requests":
        loadRequests();
        break;
      case "usage":
        loadUsage();
        break;
      case "config":
        loadConfigForm();
        break;
      case "playground":
        syncPlaygroundMeta();
        break;
      case "version":
        loadVersion();
        break;
    }
  }

  // ---------------- Overview & Sidebar Status ----------------

  async function pollOverview() {
    try {
      const ov = await api("/api/admin/overview");
      state.overview = ov;
      renderSidebar(ov);
      if (state.activeTab === "access") renderAccess();
      if (state.activeTab === "playground") syncPlaygroundMeta();
    } catch {
      $("sb-status-text").textContent = "连接断开";
      $("sb-status-text").className = "status-text error";
      $("sb-status-sub").textContent = "无法连接本地服务";
    }
  }

  function renderSidebar(ov) {
    $("sb-version").textContent = `v${ov.version}`;
    const w = ov.worker || {};
    const op = ov.worker_op;
    const statusEl = $("sb-status-text");
    const subEl = $("sb-status-sub");
    const toggleBtn = $("btn-worker-toggle");

    const activeCount = (ov.active_requests || []).length + (w.queue_depth || 0);
    const cd = ov.cooldown || {};
    const badge = $("nav-req-badge");
    if (cd.active) {
      badge.style.display = "inline-block";
      badge.textContent = `冷却 ${Math.ceil(cd.remaining_s)}s`;
    } else if (activeCount > 0) {
      badge.style.display = "inline-block";
      badge.textContent = String(activeCount);
    } else {
      badge.style.display = "none";
    }

    if (op === "stopping") {
      statusEl.textContent = "正在停止…";
      statusEl.className = "status-text starting";
      subEl.textContent = "正在关闭内置浏览器";
      toggleBtn.disabled = true;
      return;
    }
    if (op === "starting" || op === "restarting" || w.state === "starting") {
      statusEl.textContent = "启动中";
      statusEl.className = "status-text starting";
      subEl.textContent = `正在预热浏览器 (${w.uptime_s || 0}s)`;
      toggleBtn.disabled = false;
      toggleBtn.textContent = "停止服务";
      toggleBtn.className = "btn btn-danger btn-full";
      toggleBtn.dataset.action = "stop";
      return;
    }
    if (w.ready) {
      statusEl.textContent = "运行中";
      statusEl.className = "status-text ready";
      subEl.textContent = `标签页 ${w.tabs_open}/${w.tabs_target} · 执行中 ${w.tabs_busy}`;
      toggleBtn.disabled = false;
      toggleBtn.textContent = "停止服务";
      toggleBtn.className = "btn btn-danger btn-full";
      toggleBtn.dataset.action = "stop";
      return;
    }
    if (w.state === "crashed" || ov.boot_error) {
      statusEl.textContent = "异常待处理";
      statusEl.className = "status-text error";
      subEl.textContent = ov.boot_error || w.last_error || "浏览器未就绪";
      toggleBtn.disabled = false;
      toggleBtn.textContent = "启动服务";
      toggleBtn.className = "btn btn-primary btn-full";
      toggleBtn.dataset.action = "start";
      return;
    }
    statusEl.textContent = "已停止";
    statusEl.className = "status-text";
    subEl.textContent = "浏览器工作服务已关闭";
    toggleBtn.disabled = false;
    toggleBtn.textContent = "启动服务";
    toggleBtn.className = "btn btn-primary btn-full";
    toggleBtn.dataset.action = "start";
  }

  // ---------------- 1. 日志 ----------------

  function formatLogLine(e) {
    return `<div class="log-line"><span class="log-ts">${esc(e.time)}</span> <span class="log-lvl-${esc(e.level)}">[${esc(e.level)}]</span> <span class="log-src">[${esc(e.source)}]</span> ${esc(e.message)}</div>`;
  }

  function logMatchesFilter(e) {
    const level = $("log-level").value;
    const source = $("log-source").value;
    const q = ($("log-search").value || "").trim().toLowerCase();
    if (level !== "ALL" && e.level !== level) return false;
    if (source !== "all" && e.source !== source) return false;
    if (q && !e.message.toLowerCase().includes(q) && !e.source.includes(q)) return false;
    return true;
  }

  function appendLogEntries(entries) {
    if (!entries || !entries.length) return;
    const fresh = entries.filter((e) => e.seq > state.logSeq);
    if (!fresh.length) return;
    state.allLogs.push(...fresh);
    let trimmed = false;
    if (state.allLogs.length > 900) {
      state.allLogs = state.allLogs.slice(-900);
      trimmed = true;
    }
    state.logSeq = fresh[fresh.length - 1].seq;
    if (state.activeTab !== "logs") return;

    const box = $("log-container");
    if (hasSelectionInside(box)) return;
    const matched = fresh.filter(logMatchesFilter);
    if (!matched.length) return;
    if (trimmed || box.querySelector(".muted")) {
      renderLogs();
      return;
    }
    box.insertAdjacentHTML("beforeend", matched.map(formatLogLine).join(""));
    if ($("log-autoscroll").checked) {
      box.scrollTop = box.scrollHeight;
    }
  }

  function connectLogStream() {
    if (state.logStream || state.adminToken || typeof EventSource === "undefined") return;
    try {
      const es = new EventSource(`/api/admin/logs/stream?since_seq=${state.logSeq}`);
      es.onmessage = (ev) => {
        try {
          const payload = JSON.parse(ev.data);
          if (payload.reset) {
            state.allLogs = payload.entries || [];
            state.logSeq = payload.latest_seq || 0;
            if (state.activeTab === "logs") renderLogs();
          } else if (payload.entries && payload.entries.length) {
            appendLogEntries(payload.entries);
          }
        } catch {
          /* ignore malformed SSE frame */
        }
      };
      es.onerror = () => {
        disconnectLogStream();
      };
      state.logStream = es;
    } catch {
      state.logStream = null;
    }
  }

  function disconnectLogStream() {
    if (state.logStream) {
      try {
        state.logStream.close();
      } catch {
        /* ignore */
      }
      state.logStream = null;
    }
  }

  async function pollLogs(incremental = true) {
    try {
      const since = incremental ? state.logSeq : 0;
      const res = await api(`/api/admin/logs?since_seq=${since}&limit=500`);
      const serverReset = Boolean(res.reset) || (incremental && (res.latest_seq || 0) < state.logSeq);
      if (!incremental || serverReset) {
        state.allLogs = res.entries || [];
        state.logSeq = res.latest_seq || 0;
        if (state.activeTab === "logs") {
          renderLogs();
          if (serverReset) disconnectLogStream();
          connectLogStream();
        }
      } else if (res.entries && res.entries.length) {
        appendLogEntries(res.entries);
        state.logSeq = Math.max(state.logSeq, res.latest_seq || 0);
      }
    } catch {
      /* ignore transient poll error */
    }
  }

  function renderLogs() {
    const box = $("log-container");
    const filtered = state.allLogs.filter(logMatchesFilter);

    if (!filtered.length) {
      box.innerHTML = `<div class="muted" style="padding:16px 4px;">暂无匹配的日志记录</div>`;
      return;
    }

    box.innerHTML = filtered.map(formatLogLine).join("");

    if ($("log-autoscroll").checked) {
      box.scrollTop = box.scrollHeight;
    }
  }

  // ---------------- 2. 账户 ----------------

  async function loadAccount(includeModels = false) {
    try {
      if (includeModels || !state.models.length) {
        const [accData, modelsData] = await Promise.all([
          api("/api/admin/account"),
          api("/api/admin/models"),
        ]);
        state.accountData = accData;
        state.models = modelsData.models || [];
        state.defaultImageModel = modelsData.default_image_model || "seedream-5.5";
        renderAccount(accData, false);
      } else {
        const accData = await api("/api/admin/account");
        state.accountData = accData;
        renderAccount(accData, false);
      }
    } catch (err) {
      toast(`加载账户失败: ${err.message}`, "err");
    }
  }

  function renderAccount(data, forceRender = false) {
    if (!data) return;
    const acc = data.account || {};
    const w = data.worker || {};
    const enabledCount = state.models.filter((m) => m.enabled).length || 9;
    const filterQ = ($("acc-filter").value || "").trim().toLowerCase();
    const statusFilter = $("acc-status-filter").value;
    const tabsTarget = w.tabs_target || (state.overview && state.overview.config && state.overview.config.pages) || 2;

    const sig = JSON.stringify({
      acc, w, enabledCount, filterQ, statusFilter, tabsTarget,
      bootErr: state.overview && state.overview.boot_error,
    });
    if (!forceRender && sig === state.lastAccountSig) return;
    if (!forceRender && (hasSelectionInside($("acc-table-body")) || hasSelectionInside($("acc-slots-body")))) {
      return;
    }
    state.lastAccountSig = sig;

    const banner = $("acc-boot-banner");
    const bootErr = state.overview && state.overview.boot_error;
    if (!acc.present || !acc.has_sessionid) {
      banner.innerHTML = `<div class="banner banner-warn">
        <span>当前还没有有效的豆包登录态。请先登录电脑上的“豆包桌面客户端”，再点击右上角“+ 更新账户 → 从豆包桌面客户端提取”，或者手动粘贴浏览器 Cookie。</span>
      </div>`;
    } else if (bootErr) {
      banner.innerHTML = `<div class="banner banner-warn"><span>${esc(bootErr)}</span></div>`;
    } else {
      banner.innerHTML = "";
    }

    const modeMap = {
      auto: "页面内直连 (fetch) + 自动兜底",
      fetch: "仅页面内直连 (fetch)",
      ui: "网页模拟输入 (ui)",
    };
    const chPill = $("acc-channel-pill");
    chPill.textContent = `Camoufox 独立指纹 · ${modeMap[w.transport] || "页面内直连"} · 标签页 ${w.tabs_open || 0}/${tabsTarget}`;
    const bypassPill = $("acc-bypass-pill");
    if (bypassPill) {
      if (w.fetch_bypass_remaining_s > 0) {
        bypassPill.style.display = "inline-flex";
        bypassPill.textContent = `直连风控绕行中 · 临时走 UI (${fmtDuration(w.fetch_bypass_remaining_s)})`;
      } else {
        bypassPill.style.display = "none";
      }
    }

    $("acc-session-file").textContent = data.desktop_installed
      ? "已检测到本机豆包客户端"
      : "未检测到豆包桌面客户端（可使用手动粘贴导入）";

    const tbody = $("acc-table-body");
    if (!acc.present) {
      $("acc-count-title").textContent = "0 个账户";
      tbody.innerHTML = `<tr><td colspan="4" class="muted" style="text-align:center;padding:28px;">
        尚未导入任何豆包账户登录态，请点击右上角 <b>+ 更新账户</b> 提取或粘贴导入。
      </td></tr>`;
    } else {
      $("acc-count-title").textContent = "1 个豆包账户";
      const isReady = Boolean(w.ready && acc.has_sessionid);
      const daysLeft = acc.days_left;
      let badgeHtml = `<span class="badge badge-neutral">未启动</span>`;
      if (w.state === "starting") {
        badgeHtml = `<span class="badge badge-warn">预热中</span>`;
      } else if (daysLeft !== undefined && daysLeft <= 0) {
        badgeHtml = `<span class="badge badge-err">Cookie 已过期</span>`;
      } else if (isReady) {
        badgeHtml = `<span class="badge badge-ok">就绪</span>`;
      } else if (w.state === "crashed") {
        badgeHtml = `<span class="badge badge-err">浏览器异常</span>`;
      }

      const srcLabel = acc.source === "import" ? "手动粘贴导入" : "豆包桌面客户端";
      const expText =
        daysLeft !== undefined
          ? daysLeft > 0
            ? `有效期剩余 ${daysLeft} 天`
            : `已过期 (${Math.abs(daysLeft)} 天)`
          : "有效期未知";
      const titleText = `豆包网页会话 (${acc.sessionid_masked || "已加密"})`;
      const subText = `${srcLabel} · ${acc.cookie_count || 0} 条 Cookie · 提取于 ${fmtTime(acc.extracted_at)} · ${expText}`;

      const passQ = !filterQ || titleText.toLowerCase().includes(filterQ) || subText.toLowerCase().includes(filterQ);
      const passS =
        statusFilter === "all" ||
        (statusFilter === "ready" && isReady) ||
        (statusFilter === "warn" && !isReady);

      if (!passQ || !passS) {
        tbody.innerHTML = `<tr><td colspan="4" class="muted" style="text-align:center;padding:22px;">无符合筛选条件的记录</td></tr>`;
      } else {
        tbody.innerHTML = `<tr>
          <td>
            <div class="row-title">${esc(titleText)}</div>
            <div class="row-sub">${esc(subText)}</div>
          </td>
          <td style="width:120px;"><span class="dotted-stat">模型 ${enabledCount}</span></td>
          <td style="width:130px;">${badgeHtml}</td>
          <td style="width:130px;">
            <div class="row-actions">
              <button class="ghost-icon-btn" title="从豆包桌面客户端提取 Cookie" aria-label="从豆包桌面客户端提取 Cookie" onclick="window.__ui.extractSession()">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
              </button>
              <button class="ghost-icon-btn" title="手动粘贴替换 Cookie" aria-label="手动粘贴替换 Cookie" onclick="window.__ui.openImport()">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
              </button>
              <button class="ghost-icon-btn" title="重启内置浏览器" aria-label="重启内置浏览器" onclick="window.__ui.restartWorker()">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
              </button>
            </div>
          </td>
        </tr>`;
      }
    }

    // Slots table
    const slots = w.slots || [];
    const reapSec = Number(w.idle_reap_seconds || 300);
    const reapHint = w.dynamic_tabs
      ? `平时保活 1 页 · 并发按需扩展 · 副页空闲 ${Math.round(reapSec / 60)} 分钟自动回收`
      : "空闲时自动补齐并发标签页";
    $("acc-tabs-summary").textContent = w.ready
      ? `运行时长 ${fmtDuration(w.uptime_s)} · ${reapHint}`
      : `当前状态：${w.state || "stopped"}`;
    const slotsBody = $("acc-slots-body");
    if (!slots.length) {
      slotsBody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:22px;">
        ${w.state === "starting" ? "正在启动内置浏览器并打开第 1 个标签页，通常需要 35~75 秒…" : "浏览器未运行，点击左下角“启动服务”即可开启"}
      </td></tr>`;
    } else {
      const filteredSlots = slots.filter((s) => {
        const slotReady = Boolean(w.ready);
        const passSlotStatus =
          statusFilter === "all" ||
          (statusFilter === "ready" && slotReady) ||
          (statusFilter === "warn" && !slotReady);
        if (!passSlotStatus) return false;
        if (!filterQ) return true;
        const hay = [
          `标签页 #${s.index}`,
          s.has_identity ? "已捕获身份" : "待捕获",
          s.busy ? `执行中 ${s.task_id || ""} ${s.model || ""} ${s.mode || ""}` : "空闲就绪",
          s.work_mode ? "工作模式 work" : "普通模式",
        ].join(" ").toLowerCase();
        return hay.includes(filterQ) || (slotReady && "就绪".includes(filterQ));
      });
      if (!filteredSlots.length) {
        slotsBody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:22px;">无符合筛选条件的标签页</td></tr>`;
      } else {
        slotsBody.innerHTML = filteredSlots
          .map((s) => {
            const idBadge = s.has_identity
              ? `<span class="badge badge-ok">已捕获身份</span>`
              : `<span class="badge badge-warn">待捕获</span>`;
            const stBadge = s.busy
              ? `<span class="badge badge-blue">执行中 (${s.elapsed_s}s)</span>`
              : `<span class="badge badge-ok">空闲就绪</span>`;
            const workTag = s.work_mode
              ? ` <span class="badge badge-warn" style="margin-left:4px;">工作</span>`
              : "";
            const turnSub = s.thread_turns > 0 ? ` <span class="muted">(同会话 ${s.thread_turns})</span>` : "";
            const taskText = s.busy
              ? `#${esc(s.task_id)} · ${esc(s.model)} (${esc(s.mode)})`
              : "等待分配请求";
            return `<tr>
              <td class="row-title nowrap">标签页 #${s.index}${workTag}</td>
              <td>${idBadge}</td>
              <td class="nowrap">${s.turns} 轮${turnSub}</td>
              <td>${stBadge}</td>
              <td style="text-align:right;" class="mono muted">${taskText}</td>
            </tr>`;
          })
          .join("");
      }
    }
  }

  // ---------------- 3. 接入 ----------------

  function resolvePublicOrigin(ov) {
    const host = window.location.hostname || "";
    const isLocalHost = host === "127.0.0.1" || host === "localhost" || host === "::1";
    if (!isLocalHost && window.location.origin && /^https?:\/\//i.test(window.location.origin)) {
      return window.location.origin.replace(/\/$/, "");
    }
    return (ov && ov.listen && ov.listen.base_url) || window.location.origin.replace(/\/$/, "");
  }

  function renderAccess() {
    const ov = state.overview;
    if (!ov) return;
    const base = resolvePublicOrigin(ov);
    const v1 = `${base}/v1`;
    const apiKey = (ov.config && ov.config.api_key) || "";
    const keyShown = apiKey
      ? (state.revealApiKey ? apiKey : maskSecret(apiKey))
      : "sk-doubao-local";

    $("acc-v1-url").textContent = v1;
    $("acc-img-url").textContent = `${base}/v1/images/generations`;
    const revealRow = $("acc-key-reveal-row");
    if (apiKey) {
      $("acc-key-status").textContent = "已启用密钥校验";
      $("acc-key-status").style.color = "var(--success)";
      $("acc-key-hint").textContent = `客户端必须填写已配置的 API Key（长度 ${apiKey.length} 位）`;
      if (revealRow) revealRow.style.display = "flex";
      const toggleBtn = $("btn-toggle-key-mask");
      if (toggleBtn) toggleBtn.textContent = state.revealApiKey ? "隐藏密钥" : "显示完整密钥";
    } else {
      $("acc-key-status").textContent = "免密模式（仅本机推荐）";
      $("acc-key-status").style.color = "var(--text)";
      $("acc-key-hint").textContent = "客户端随便填任意非空字符串（如 sk-doubao）即可通过";
      if (revealRow) revealRow.style.display = "none";
    }

    const disabledSet = new Set((ov.config && ov.config.disabled_models) || []);
    const allImgCatalog = [
      ["seedream-5.5", "最新 Seedream 5.5，走每日免费额度"],
      ["seedream-5.0-pro", "Seedream 5.0 Pro 高画质版"],
      ["seedream-5.0-flash", "Seedream 5.0 快速版"],
      ["seedream-4.5", "Seedream 4.5 稳定经典版"],
      ["seedream-4.0", "Seedream 4.0 轻量版"],
      ["work", "工作模式智能体生图，消耗账号积分，不受每日免费次数限制"],
    ];
    const enabledImgList = allImgCatalog.filter(([id]) => !disabledSet.has(id));
    const enabledImgLines = enabledImgList
      .map(([id, desc]) => `  - ${id.padEnd(18, " ")}（${desc}）`)
      .join("\n") || "  - （所有生图模型均已停用，请在“模型目录”启用）";

    const enabledChatLines = [
      ["doubao", "支持流式输出 stream=true"],
      ["doubao-pro", "豆包对话兼容别名"],
      ["doubao-2.1-pro", "豆包 2.1 Pro 兼容别名"],
    ]
      .filter(([id]) => !disabledSet.has(id))
      .map(([id, desc]) => `  - ${id.padEnd(18, " ")}（${desc}）`)
      .join("\n") || "  - （所有对话模型均已停用，请在“模型目录”启用）";

    const defImg = (ov.config && ov.config.default_image_model) || "seedream-5.5";
    const sampleImgModel = !disabledSet.has(defImg)
      ? defImg
      : ((enabledImgList[0] && enabledImgList[0][0]) || "seedream-5.5");

    const snippets = {
      client: `【Cherry Studio / NextChat / SillyTavern / OpenAI 兼容客户端】

API 类型 / 提供商 : OpenAI 兼容 (OpenAI Compatible)
API 地址 (Base URL): ${v1}
API 密钥 (API Key) : ${keyShown}

当前已启用的常用生图模型 ID:
${enabledImgLines}

当前已启用的对话模型 ID:
${enabledChatLines}`,

      "curl-img": `curl -X POST "${v1}/images/generations" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${keyShown}" \\
  -d '{
    "model": "${sampleImgModel}",
    "prompt": "一只戴着飞行员护目镜的柴犬坐在复古摩托跨斗里，日落海滨公路，写实摄影",
    "size": "16:9",
    "n": 1,
    "response_format": "b64_json"
  }'`,

      "curl-work": `curl -X POST "${v1}/images/generations" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${keyShown}" \\
  -d '{
    "model": "work",
    "reasoning_effort": "low",
    "size": "16:9",
    "prompt": "赛博朋克雨夜重庆洪崖洞，霓虹倒影，超广角电影感"
  }'`,

      python: `from openai import OpenAI
import base64

client = OpenAI(
    base_url="${v1}",
    api_key="${keyShown}",
)

# 1. 指定模型与 16:9 比例生图
img = client.images.generate(
    model="${sampleImgModel}",
    prompt="水墨国风插画，白鹤掠过云雾缭绕的青绿群山",
    size="1536x864",   # 自动映射为 16:9，也可直接传 "16:9"
    n=1,
)
with open("output.png", "wb") as f:
    f.write(base64.b64decode(img.data[0].b64_json))

# 2. 实时流式对话
stream = client.chat.completions.create(
    model="doubao",
    messages=[{"role": "user", "content": "用三句话介绍你自己"}],
    stream=True,
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="", flush=True)`,
    };

    $("snippet-box").textContent = snippets[state.activeSnippet] || snippets.client;
  }

  // ---------------- 4. 模型目录 ----------------

  async function loadModels() {
    try {
      const res = await api("/api/admin/models");
      state.models = res.models || [];
      state.defaultImageModel = res.default_image_model;
      renderModels();
      syncModelDropdowns();
    } catch (err) {
      toast(`加载模型目录失败: ${err.message}`, "err");
    }
  }

  function syncModelDropdowns() {
    const disabledSet = new Set(
      (state.models || []).filter((m) => !m.enabled).map((m) => m.id)
    );
    const cfgSet = new Set(
      (state.overview && state.overview.config && state.overview.config.disabled_models) || []
    );
    for (const id of cfgSet) disabledSet.add(id);

    for (const selectId of ["pg-img-model", "cfg-def-model", "pg-chat-model"]) {
      const sel = $(selectId);
      if (!sel) continue;
      let firstEnabled = "";
      Array.from(sel.options).forEach((opt) => {
        if (!opt.dataset.baseLabel) opt.dataset.baseLabel = opt.textContent;
        const isDisabled = disabledSet.has(opt.value);
        opt.disabled = isDisabled && (selectId !== "cfg-def-model" || sel.value !== opt.value);
        opt.textContent = isDisabled
          ? `${opt.dataset.baseLabel}（已停用）`
          : opt.dataset.baseLabel;
        if (!isDisabled && !firstEnabled) firstEnabled = opt.value;
      });
      if ((selectId === "pg-img-model" || selectId === "pg-chat-model") && disabledSet.has(sel.value) && firstEnabled) {
        sel.value = firstEnabled;
        if (selectId === "pg-img-model") {
          $("pg-effort-wrap").style.display = sel.value === "work" ? "flex" : "none";
        }
      }
    }
  }

  function syncPlaygroundMeta() {
    syncModelDropdowns();
    const banner = $("pg-ratio-override-banner");
    const sizeSel = $("pg-img-size");
    const forceRatio = (state.overview && state.overview.config && state.overview.config.force_image_ratio) || "";
    if (sizeSel) {
      if (forceRatio) {
        if (!sizeSel.dataset.userRatio) sizeSel.dataset.userRatio = sizeSel.value;
        if (Array.from(sizeSel.options).some((o) => o.value === forceRatio)) {
          sizeSel.value = forceRatio;
        }
        sizeSel.disabled = true;
        sizeSel.title = `已在服务配置中开启全局比例覆盖：${forceRatio}`;
      } else {
        if (sizeSel.disabled && sizeSel.dataset.userRatio) {
          sizeSel.value = sizeSel.dataset.userRatio;
          delete sizeSel.dataset.userRatio;
        }
        sizeSel.disabled = false;
        sizeSel.title = "";
      }
    }
    if (!banner) return;
    if (forceRatio) {
      banner.style.display = "block";
      banner.innerHTML = `<div class="banner banner-warn" style="margin:0;padding:8px 11px;font-size:12px;">
        <span>当前服务配置已开启全局比例覆盖：<b>${esc(forceRatio)}</b>（此处已自动锁定该比例）</span>
        <button class="btn btn-sm" type="button" onclick="window.__ui.gotoTab('config')">去修改</button>
      </div>`;
    } else {
      banner.style.display = "none";
      banner.innerHTML = "";
    }
  }

  function renderModels() {
    const q = ($("models-search").value || "").trim().toLowerCase();
    const kind = $("models-kind").value;
    const tbody = $("models-tbody");

    const list = state.models.filter((m) => {
      if (kind !== "all" && m.kind !== kind) return false;
      if (!q) return true;
      const hay = `${m.id} ${m.backend} ${(m.aliases || []).join(" ")} ${m.description}`.toLowerCase();
      return hay.includes(q);
    });

    const billingBadge = (m) => {
      if (m.billing === "credits") return `<span class="badge badge-warn">消耗账号积分</span>`;
      if (m.billing === "free_quota") return `<span class="badge badge-blue">每日免费额度</span>`;
      return `<span class="badge badge-ok">免费对话</span>`;
    };

    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:24px;">无匹配的模型</td></tr>`;
      return;
    }

    tbody.innerHTML = list
      .map((m) => {
        const aliases = (m.aliases || []).length
          ? `别名: ${(m.aliases || []).join(", ")}`
          : m.description;
        const defTag = m.is_default
          ? `<span class="badge badge-ok" style="margin-left:6px;">默认生图</span>`
          : "";
        const setDefBtn =
          (m.kind === "image" || m.kind === "work") && !m.is_default && m.enabled
            ? `<button class="btn btn-sm" onclick="window.__ui.setDefaultModel('${esc(m.id)}')">设为默认</button>`
            : "";
        return `<tr>
          <td>
            <div class="row-title mono">${esc(m.id)}${defTag}</div>
            <div class="row-sub">${esc(m.description)}${m.aliases && m.aliases.length ? " · " + esc(aliases) : ""}</div>
          </td>
          <td class="mono nowrap">${esc(m.backend)}</td>
          <td class="nowrap">${billingBadge(m)}</td>
          <td class="muted nowrap">${m.requests || 0} 次 · ${m.avg_latency_s || 0}s</td>
          <td>
            <div class="row-actions" style="gap:10px;">
              ${setDefBtn}
              <label class="switch" title="启用或停用该模型">
                <input type="checkbox" aria-label="启用或停用 ${esc(m.id)}" ${m.enabled ? "checked" : ""} onchange="window.__ui.toggleModel('${esc(m.id)}', this.checked)" />
                <span class="slider"></span>
              </label>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  // ---------------- 5. 冷却与请求 ----------------

  async function loadRequests() {
    try {
      const data = await api("/api/admin/requests");
      renderRequests(data);
    } catch (err) {
      toast(`读取请求状态失败: ${err.message}`, "err");
    }
  }

  function renderRequests(data) {
    const cd = data.cooldown || {};
    const fq = data.free_quota || {};
    const w = data.worker || {};
    const active = data.active || [];
    const recent = data.recent || [];

    const cdWrap = $("cooldown-card-wrap");
    if (cd.active) {
      cdWrap.innerHTML = `<div class="banner banner-warn">
        <div>
          <b>⚠️ 风控冷却保护已开启（剩余 ${Math.ceil(cd.remaining_s)} 秒）</b>
          <div style="font-size:12px;margin-top:2px;">触发原因：${esc(cd.reason || "豆包上游限流 / 滑块校验")}</div>
        </div>
        <button class="btn btn-sm" onclick="window.__ui.clearCooldown()">立即解除冷却</button>
      </div>`;
    } else {
      cdWrap.innerHTML = `<div class="banner banner-ok">
        <span>✓ 当前无风控冷却限制，接口正常放行所有请求</span>
      </div>`;
    }

    const qWrap = $("quota-card-wrap");
    if (qWrap) {
      if (fq.exhausted) {
        const action = (state.overview && state.overview.config && state.overview.config.free_quota_exhausted_action) || "fail_fast";
        const actionDesc =
          action === "fallback_work"
            ? "当前策略：自动切换至 work 积分模式"
            : action === "fail_fast"
              ? "当前策略：快速拦截返回 429（不重复请求上游）"
              : "当前策略：继续试探上游";
        qWrap.innerHTML = `<div class="banner banner-warn">
          <div>
            <b>🎨 今日免费生图额度已用尽（${esc(fq.date)}，次日 00:00 自动重置）</b>
            <div style="font-size:12px;margin-top:2px;">${esc(actionDesc)}${fq.reason ? " · " + esc(fq.reason) : ""}</div>
          </div>
          <button class="btn btn-sm" onclick="window.__ui.clearFreeQuota()">清除耗尽标记</button>
        </div>`;
      } else {
        qWrap.innerHTML = "";
      }
    }

    $("req-kpi-active").textContent = `${active.length} / ${w.queue_depth || 0}`;
    $("req-kpi-tabs").textContent = `浏览器标签页 ${w.tabs_open || 0}/${w.tabs_target || 2}（繁忙 ${w.tabs_busy || 0}）`;
    $("req-kpi-cdhits").textContent = String(cd.total_hits || 0);
    $("req-kpi-restarts").textContent = `${w.restart_count || 0} 次`;
    $("req-kpi-uptime").textContent = `崩溃次数 ${w.crash_count || 0} · 运行 ${fmtDuration(w.uptime_s)}`;

    $("active-req-count").textContent = `${active.length} 条`;
    const activeBody = $("active-req-tbody");
    const recentBody = $("recent-req-tbody");

    // Preserve active text selection while still keeping KPIs fresh.
    const reqSig = JSON.stringify({ active, recent });
    if (reqSig === state.lastRequestsSig) return;
    if (hasSelectionInside(activeBody) || hasSelectionInside(recentBody)) return;
    state.lastRequestsSig = reqSig;

    if (!active.length) {
      activeBody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:18px;">当前没有正在执行的请求</td></tr>`;
    } else {
      activeBody.innerHTML = active
        .map(
          (a) => `<tr>
          <td class="mono nowrap">#${esc(a.id)}</td>
          <td class="nowrap"><span class="badge badge-blue">${esc(a.kind)}</span> <span class="mono">${esc(a.model)}</span></td>
          <td class="mono nowrap">${esc(a.ratio)}</td>
          <td class="summary-cell"><div class="summary-line">${esc(a.prompt_preview)}</div></td>
          <td style="text-align:right;" class="mono nowrap">${a.elapsed_s}s</td>
        </tr>`
        )
        .join("");
    }

    state.recentById = {};
    recent.forEach((r) => {
      state.recentById[r.id] = r;
    });

    if (!recent.length) {
      recentBody.innerHTML = `<tr><td colspan="6" class="muted" style="text-align:center;padding:22px;">暂无历史请求记录</td></tr>`;
    } else {
      recentBody.innerHTML = recent
        .map((r) => {
          let st = `<span class="badge badge-ok">成功 200</span>`;
          if (r.status === "rate_limited") {
            st = `<span class="badge badge-warn">限流 ${r.http_status}</span>`;
          } else if (r.status === "cancelled") {
            st = `<span class="badge badge-neutral">取消 ${r.http_status}</span>`;
          } else if (r.status !== "ok") {
            st = `<span class="badge badge-err">失败 ${r.http_status}</span>`;
          }
          const resInfo =
            r.status === "ok"
              ? `${r.duration_s}s` +
                (r.images_count ? ` · ${r.images_count}张图` : " · 文本") +
                (r.credits_est ? ` · ~${r.credits_est}积分` : "")
              : `${r.duration_s}s`;
          const promptLine = r.prompt_preview
            ? `<div class="summary-line">${esc(r.prompt_preview)}</div>`
            : "";
          const errLine = r.error
            ? `<div class="summary-line summary-err">[错误] ${esc(r.error)}</div>`
            : "";
          return `<tr class="clickable-row" onclick="window.__ui.openReqDetail('${esc(r.id)}')">
            <td class="nowrap">
              <div class="mono" style="font-size:12px;">${esc((r.finished_time || "").slice(5))}</div>
              <div class="row-sub mono">#${esc(r.id)}</div>
            </td>
            <td class="nowrap">
              <div class="mono" style="font-weight:600;">${esc(r.model)}</div>
              <div class="row-sub">比例: ${esc(r.ratio || "auto")}</div>
            </td>
            <td class="mono muted nowrap">${esc(r.transport)}</td>
            <td class="nowrap">${st}</td>
            <td class="mono nowrap">${esc(resInfo)}</td>
            <td class="summary-cell">${promptLine}${errLine}</td>
          </tr>`;
        })
        .join("");
    }
  }

  // ---------------- 6. 用量 ----------------

  async function loadUsage() {
    try {
      const data = await api("/api/admin/usage?days=14");
      renderUsage(data);
    } catch (err) {
      toast(`加载用量统计失败: ${err.message}`, "err");
    }
  }

  function renderUsage(u) {
    const td = u.today || {};
    const tot = u.totals || {};

    $("u-today-req").textContent = `${td.ok || 0} / ${td.requests || 0}`;
    $("u-total-req").textContent = `累计总请求 ${tot.requests || 0} 次 · 对话 ${tot.chat_turns || 0} 次`;
    $("u-free-img").textContent = `${td.free_images || 0} / ${tot.free_images || 0} 张`;
    $("u-credits").textContent = `${(tot.credits_est || 0).toFixed(1)} 积分`;
    $("u-credits-foot").textContent = `今日 ${(td.credits_est || 0).toFixed(1)} 积分 · 累计积分生图 ${tot.work_images || 0} 张`;
    $("u-rate").textContent = `${u.success_rate ?? 100}%`;
    $("u-latency").textContent = `平均响应耗时 ${u.avg_latency_s || 0} 秒`;

    // Chart
    const series = u.daily_series || [];
    const maxVal = Math.max(1, ...series.map((d) => d.requests || 0));
    $("usage-chart").innerHTML = series
      .map((d) => {
        const hTotal = Math.round(((d.requests || 0) / maxVal) * 120);
        const totalParts = Math.max(1, (d.free_images || 0) + (d.work_images || 0) + (d.chat_turns || 0) + (d.errors || 0));
        const hFree = Math.round(((d.free_images || 0) / totalParts) * hTotal);
        const hWork = Math.round(((d.work_images || 0) / totalParts) * hTotal);
        const hChat = Math.round(((d.chat_turns || 0) / totalParts) * hTotal);
        const hErr = Math.round(((d.errors || 0) / totalParts) * hTotal);
        const tip = `${d.date}\n总请求: ${d.requests}\n免费生图: ${d.free_images}\n积分生图: ${d.work_images}\n对话: ${d.chat_turns}\n失败: ${d.errors}`;
        return `<div class="chart-col" title="${esc(tip)}">
          <div class="chart-count">${d.requests ? d.requests : ""}</div>
          <div class="chart-bar-stack" style="height:${Math.max(3, hTotal)}px;">
            <div class="bar-seg-free" style="height:${hFree}px;"></div>
            <div class="bar-seg-work" style="height:${hWork}px;"></div>
            <div class="bar-seg-chat" style="height:${hChat}px;"></div>
            <div class="bar-seg-err" style="height:${hErr}px;"></div>
          </div>
          <div class="chart-label">${esc(d.label)}</div>
        </div>`;
      })
      .join("");

    const mBody = $("usage-models-tbody");
    const models = u.models || [];
    if (!models.length) {
      mBody.innerHTML = `<tr><td colspan="6" class="muted" style="text-align:center;padding:22px;">尚无模型调用记录</td></tr>`;
    } else {
      mBody.innerHTML = models
        .map(
          (m) => `<tr>
          <td class="mono row-title">${esc(m.model)}</td>
          <td>${m.requests}</td>
          <td><span style="color:var(--success)">${m.ok}</span> / <span style="color:var(--danger)">${m.errors}</span></td>
          <td>${m.images || 0} 张</td>
          <td>${m.credits_est ? m.credits_est.toFixed(1) : "-"}</td>
          <td style="text-align:right;" class="mono">${m.avg_latency_s}s</td>
        </tr>`
        )
        .join("");
    }
  }

  // ---------------- 7. 服务配置 ----------------

  async function loadConfigForm() {
    try {
      const res = await api("/api/admin/config");
      const c = res.config || {};
      const listen = res.listen || {};
      $("cfg-host").value = c.host ?? "127.0.0.1";
      $("cfg-port").value = c.port ?? 2077;
      const portNote = $("cfg-port-runtime-note");
      if (portNote) {
        if (listen.port && Number(listen.port) !== Number(c.port)) {
          portNote.style.display = "inline-flex";
          portNote.textContent = `当前实际运行端口 ${listen.port}`;
        } else {
          portNote.style.display = "none";
        }
      }
      $("cfg-apikey").value = c.api_key ?? "";
      state.adminPasswordSet = Boolean(c.admin_password_set);
      state.clearAdminPassword = false;
      const pwdInput = $("cfg-admin-pwd");
      const pwdBadge = $("cfg-admin-pwd-badge");
      const clearPwdBtn = $("btn-clear-admin-pwd");
      if (pwdInput) {
        pwdInput.value = "";
        pwdInput.placeholder = state.adminPasswordSet
          ? "已设置管理密码（留空表示保持不变）"
          : "留空则管理界面仅限本机访问";
      }
      if (pwdBadge) pwdBadge.style.display = state.adminPasswordSet ? "inline-flex" : "none";
      if (clearPwdBtn) {
        clearPwdBtn.style.display = state.adminPasswordSet ? "inline-flex" : "none";
        clearPwdBtn.textContent = "清除密码";
      }
      $("cfg-pages").value = c.pages ?? 2;
      $("cfg-transport").value = c.transport ?? "auto";
      $("cfg-headless").checked = Boolean(c.headless);
      $("cfg-autorestart").checked = Boolean(c.auto_restart);
      $("cfg-reuse-conv").checked = Boolean(c.reuse_conversation);
      $("cfg-reuse-max-turns").value = c.reuse_max_turns ?? 20;
      $("cfg-inject-guard").checked = c.inject_single_image_guard !== false;
      $("cfg-retry-transient").checked = c.retry_transient_errors !== false;
      $("cfg-keepalive-ws").checked = Boolean(c.keepalive_whitespace);
      $("cfg-def-model").value = c.default_image_model ?? "seedream-5.5";
      $("cfg-force-ratio").value = c.force_image_ratio ?? "";
      $("cfg-quota-action").value = c.free_quota_exhausted_action ?? "fail_fast";
      $("cfg-effort").value = c.default_reasoning_effort ?? "low";
      $("cfg-img-timeout").value = c.image_timeout ?? 240;
      $("cfg-chat-timeout").value = c.chat_timeout ?? 240;
      $("cfg-cooldown").value = c.cooldown_seconds ?? 120;
      $("cfg-credit-unit").value = c.work_credit_per_image ?? 12.71;
      syncModelDropdowns();
    } catch (err) {
      toast(`读取配置失败: ${err.message}`, "err");
    }
  }

  async function saveConfigForm() {
    const newAdminPwd = $("cfg-admin-pwd").value.trim();
    const payload = {
      host: $("cfg-host").value.trim(),
      port: Number($("cfg-port").value),
      api_key: $("cfg-apikey").value.trim(),
      pages: Number($("cfg-pages").value),
      transport: $("cfg-transport").value,
      headless: $("cfg-headless").checked,
      auto_restart: $("cfg-autorestart").checked,
      reuse_conversation: $("cfg-reuse-conv").checked,
      reuse_max_turns: Number($("cfg-reuse-max-turns").value),
      inject_single_image_guard: $("cfg-inject-guard").checked,
      retry_transient_errors: $("cfg-retry-transient").checked,
      keepalive_whitespace: $("cfg-keepalive-ws").checked,
      default_image_model: $("cfg-def-model").value,
      force_image_ratio: $("cfg-force-ratio").value,
      free_quota_exhausted_action: $("cfg-quota-action").value,
      default_reasoning_effort: $("cfg-effort").value,
      image_timeout: Number($("cfg-img-timeout").value),
      chat_timeout: Number($("cfg-chat-timeout").value),
      cooldown_seconds: Number($("cfg-cooldown").value),
      work_credit_per_image: Number($("cfg-credit-unit").value),
    };
    if (state.clearAdminPassword) {
      payload.clear_admin_password = true;
    } else if (newAdminPwd) {
      payload.admin_password = newAdminPwd;
    }
    try {
      const res = await api("/api/admin/config", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      if (state.adminToken) {
        if (state.clearAdminPassword) {
          state.adminToken = "";
          sessionStorage.removeItem("db2api_admin_token");
        } else if (newAdminPwd) {
          state.adminToken = newAdminPwd;
          sessionStorage.setItem("db2api_admin_token", newAdminPwd);
        }
      }
      toast("配置已保存到 config.json", "ok");
      await loadConfigForm();
      const banner = $("cfg-banner");
      if (res.needs_app_restart) {
        banner.innerHTML = `<div class="banner banner-warn"><span>你修改了监听地址或端口，关闭并重新打开本软件后生效。</span></div>`;
      } else if (res.needs_worker_restart) {
        banner.innerHTML = `<div class="banner banner-warn">
          <span>你修改了标签页并发数或浏览器窗口显示开关，重启内置浏览器后立即生效。</span>
          <button class="btn btn-sm btn-primary" onclick="window.__ui.restartWorker()">立即重启浏览器</button>
        </div>`;
      } else {
        banner.innerHTML = "";
      }
      pollOverview();
    } catch (err) {
      toast(`保存失败: ${err.message}`, "err");
    }
  }

  // ---------------- 8. API 试用 ----------------

  function authHeaders() {
    const headers = { "Content-Type": "application/json" };
    const key = state.overview && state.overview.config && state.overview.config.api_key;
    if (key) headers["Authorization"] = `Bearer ${key}`;
    return headers;
  }

  async function runPlaygroundDraw() {
    if (state.drawing) return;
    const prompt = $("pg-img-prompt").value.trim();
    if (!prompt) {
      toast("请先输入画面提示词", "warn");
      return;
    }
    const model = $("pg-img-model").value;
    const forceRatio = (state.overview && state.overview.config && state.overview.config.force_image_ratio) || "";
    const size = forceRatio || $("pg-img-size").value;
    const n = Number($("pg-img-n").value) || 1;
    const effort = $("pg-img-effort").value;

    state.drawing = true;
    state.drawAbort = new AbortController();
    const btn = $("btn-pg-draw");
    const cancelBtn = $("btn-pg-draw-cancel");
    const timerEl = $("pg-img-timer");
    const box = $("pg-img-result");
    btn.disabled = true;
    btn.textContent = "正在生成中…";
    if (cancelBtn) cancelBtn.style.display = "inline-flex";

    const t0 = Date.now();
    const tick = setInterval(() => {
      const sec = ((Date.now() - t0) / 1000).toFixed(1);
      timerEl.textContent = `正在生成 (${model}, ${size})… ${sec}s`;
    }, 200);

    box.innerHTML = `<div class="muted" style="padding:56px 20px;text-align:center;">
      正在请求豆包生成图片，普通模式约 15~25 秒，工作模式约 30~55 秒，请稍候…
    </div>`;

    try {
      const body = { model, prompt, size, n, response_format: "b64_json" };
      if (model === "work") body.reasoning_effort = effort;

      const resp = await fetch("/v1/images/generations", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify(body),
        signal: state.drawAbort.signal,
      });
      const rawText = await resp.text();
      let data = {};
      try {
        data = rawText.trim() ? JSON.parse(rawText) : {};
      } catch {
        if (!resp.ok) throw new Error(rawText.slice(0, 200) || `HTTP ${resp.status}`);
        throw new Error(`服务端返回了非 JSON 响应 (HTTP ${resp.status})`);
      }
      if (!resp.ok || data.error) {
        const msg = data.detail || (data.error && data.error.message) || `HTTP ${resp.status}`;
        throw new Error(msg);
      }

      const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
      const imgs = data.data || [];
      const actualRatio = data.ratio || size;
      timerEl.textContent = `生成完成 · 共 ${imgs.length} 张 · 耗时 ${elapsed}s · 后端 ${data.backend || model} (${actualRatio})`;

      box.innerHTML = `<div class="img-gallery">${imgs
        .map((item, idx) => {
          const mime = item.mime_type || "image/png";
          const ext = mimeToExt(mime);
          const src = item.b64_json ? `data:${mime};base64,${item.b64_json}` : item.url;
          return `<div class="img-card">
            <img src="${src}" alt="generated-${idx}" onclick="window.__ui.openLightbox(this.src, 'doubao_${Date.now()}_${idx + 1}.${ext}')" />
            <div class="img-card-bar">
              <span>#${idx + 1} · ${esc(data.backend || model)} (${esc(actualRatio)})</span>
              <a class="btn btn-sm" href="${src}" download="doubao_${Date.now()}_${idx + 1}.${ext}">保存图片</a>
            </div>
          </div>`;
        })
        .join("")}</div>`;
      pollOverview();
    } catch (err) {
      if (err && err.name === "AbortError") {
        timerEl.textContent = "已取消";
        box.innerHTML = `<div class="muted" style="padding:48px 20px;text-align:center;">已取消本次生图请求</div>`;
        toast("已取消本次生图请求", "warn");
      } else {
        timerEl.textContent = "生成失败";
        box.innerHTML = `<div class="banner banner-warn" style="margin:0;"><span>${esc(err.message)}</span></div>`;
        toast(err.message, "err");
      }
    } finally {
      clearInterval(tick);
      state.drawing = false;
      state.drawAbort = null;
      btn.disabled = false;
      btn.textContent = "开始生成图片";
      if (cancelBtn) cancelBtn.style.display = "none";
    }
  }

  function renderChatBubbleContent(bubble, text) {
    if (!text) {
      bubble.textContent = "";
      return;
    }
    // Render safely with markdown images/code when markdown syntax appears.
    if (/!\[[^\]]*\]\(https?:\/\/|`[^`]+`|\*\*[^*]+\*\*/.test(text)) {
      bubble.innerHTML = renderMarkdownSafe(text);
    } else {
      bubble.textContent = text;
    }
  }

  async function runPlaygroundChat() {
    if (state.chatting) return;
    const input = $("pg-chat-input");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";

    const chatBox = $("pg-chat-box");
    const userBubble = document.createElement("div");
    userBubble.className = "chat-msg user";
    userBubble.textContent = text;
    chatBox.appendChild(userBubble);

    const botBubble = document.createElement("div");
    botBubble.className = "chat-msg assistant";
    botBubble.textContent = "思考中…";
    chatBox.appendChild(botBubble);
    chatBox.scrollTop = chatBox.scrollHeight;

    state.chatHistory.push({ role: "user", content: text });
    state.chatting = true;
    state.chatAbort = new AbortController();
    $("btn-pg-chat-send").disabled = true;
    const cancelChatBtn = $("btn-pg-chat-cancel");
    if (cancelChatBtn) cancelChatBtn.style.display = "inline-flex";

    let reply = "";
    const consumeSseBlock = (block) => {
      for (const line of block.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const raw = line.slice(5).trim();
        if (!raw || raw === "[DONE]") continue;
        const parsed = JSON.parse(raw);
        if (parsed.error) throw new Error(parsed.error.message);
        const piece = parsed.choices?.[0]?.delta?.content || "";
        if (piece) {
          reply += piece;
          renderChatBubbleContent(botBubble, reply);
          chatBox.scrollTop = chatBox.scrollHeight;
        }
      }
    };

    try {
      const resp = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({
          model: $("pg-chat-model").value,
          messages: state.chatHistory,
          stream: true,
        }),
        signal: state.chatAbort.signal,
      });
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.detail || (errData.error && errData.error.message) || `HTTP ${resp.status}`);
      }

      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      botBubble.textContent = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true }).replace(/\r\n/g, "\n");
        const parts = buf.split("\n\n");
        buf = parts.pop() || "";
        for (const block of parts) {
          consumeSseBlock(block);
        }
      }
      buf += dec.decode().replace(/\r\n/g, "\n");
      if (buf.trim()) {
        for (const block of buf.split("\n\n")) {
          if (block.trim()) consumeSseBlock(block);
        }
      }
      if (!reply) botBubble.textContent = "(空回复)";
      state.chatHistory.push({ role: "assistant", content: reply });
    } catch (err) {
      if (err && err.name === "AbortError") {
        if (reply) {
          renderChatBubbleContent(botBubble, `${reply}\n\n[已停止生成]`);
          state.chatHistory.push({ role: "assistant", content: reply });
        } else {
          botBubble.textContent = "[已停止生成]";
          state.chatHistory.pop();
        }
      } else {
        botBubble.textContent = `[请求出错] ${err.message}`;
        state.chatHistory.pop();
      }
    } finally {
      state.chatting = false;
      state.chatAbort = null;
      $("btn-pg-chat-send").disabled = false;
      if (cancelChatBtn) cancelChatBtn.style.display = "none";
    }
  }

  // ---------------- 9. 版本与更新 ----------------

  function fmtVer(ver) {
    const s = String(ver || "").trim();
    if (!s) return "-";
    return /^[vV]/.test(s) ? `v${s.slice(1)}` : `v${s}`;
  }

  function fmtIsoLocal(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtBytes(bytes) {
    const n = Number(bytes || 0);
    if (!n || n <= 0) return "";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function isSafeHttpUrl(url) {
    return /^https?:\/\/[^\s"'<>]+$/i.test(String(url || "").trim());
  }

  function renderInlineMd(rawText) {
    const escaped = esc(rawText).replace(/'/g, "&#39;");
    const parts = escaped.split(/(`[^`\n]+`)/g);
    return parts.map((part) => {
      if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
        return `<code>${part.slice(1, -1)}</code>`;
      }
      let out = part;
      out = out.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, (_, alt, rawUrl) => {
        const unescapedUrl = rawUrl.replace(/&amp;/g, "&");
        if (!isSafeHttpUrl(unescapedUrl)) return alt;
        const safeUrl = esc(unescapedUrl);
        return `<img src="${safeUrl}" alt="${alt}" onclick="window.__ui.openLightbox(this.src, 'doubao_chat.png')" />`;
      });
      out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, rawUrl) => {
        const unescapedUrl = rawUrl.replace(/&amp;/g, "&");
        if (!isSafeHttpUrl(unescapedUrl)) return label;
        return `<a href="${esc(unescapedUrl)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
      });
      out = out.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
      out = out.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
      return out;
    }).join("");
  }

  function renderMarkdownSafe(md) {
    const text = String(md || "").replace(/\r\n?/g, "\n").trim();
    if (!text) return "";

    const lines = text.split("\n");
    const html = [];
    let i = 0;

    const isTableSep = (line) => /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
    const splitTableRow = (line) => line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());

    while (i < lines.length) {
      const line = lines[i];

      // Fenced code block
      if (/^\s*```/.test(line)) {
        const codeLines = [];
        i += 1;
        while (i < lines.length && !/^\s*```/.test(lines[i])) {
          codeLines.push(esc(lines[i]));
          i += 1;
        }
        if (i < lines.length) i += 1;
        html.push(`<pre><code>${codeLines.join("\n")}</code></pre>`);
        continue;
      }

      // Blank line
      if (!line.trim()) {
        i += 1;
        continue;
      }

      // Heading
      const hm = line.match(/^\s*(#{1,4})\s+(.+?)\s*#*$/);
      if (hm) {
        const level = hm[1].length;
        html.push(`<h${level}>${renderInlineMd(hm[2])}</h${level}>`);
        i += 1;
        continue;
      }

      // Table
      if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
        const headers = splitTableRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
          rows.push(splitTableRow(lines[i]));
          i += 1;
        }
        const thead = `<thead><tr>${headers.map((h) => `<th>${renderInlineMd(h)}</th>`).join("")}</tr></thead>`;
        const tbody = rows.length
          ? `<tbody>${rows.map((r) => `<tr>${headers.map((_, idx) => `<td>${renderInlineMd(r[idx] || "")}</td>`).join("")}</tr>`).join("")}</tbody>`
          : "";
        html.push(`<div class="md-table-wrap"><table class="md-table">${thead}${tbody}</table></div>`);
        continue;
      }

      // Unordered list
      if (/^\s*[-*+]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          items.push(`<li>${renderInlineMd(lines[i].replace(/^\s*[-*+]\s+/, ""))}</li>`);
          i += 1;
        }
        html.push(`<ul>${items.join("")}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(`<li>${renderInlineMd(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
          i += 1;
        }
        html.push(`<ol>${items.join("")}</ol>`);
        continue;
      }

      // Blockquote
      if (/^\s*>\s?/.test(line)) {
        const qLines = [];
        while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
          qLines.push(renderInlineMd(lines[i].replace(/^\s*>\s?/, "")));
          i += 1;
        }
        html.push(`<blockquote>${qLines.join("<br>")}</blockquote>`);
        continue;
      }

      // Paragraph
      const pLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^\s*```/.test(lines[i]) &&
        !/^\s*#{1,4}\s+/.test(lines[i]) &&
        !/^\s*[-*+]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !/^\s*>\s?/.test(lines[i]) &&
        !(lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]))
      ) {
        pLines.push(renderInlineMd(lines[i]));
        i += 1;
      }
      html.push(`<p>${pLines.join("<br>")}</p>`);
    }

    return html.join("");
  }

  function renderUpdateState(data) {
    const dot = $("nav-version-dot");
    if (dot) {
      dot.hidden = !(data && data.ok && data.has_update);
    }

    const curVer = (data && data.current_version) || (state.overview && state.overview.version) || "0.2.1";
    const curEl = $("ver-current");
    const latestEl = $("ver-latest");
    const pubEl = $("ver-published");
    const pillEl = $("ver-status-pill");
    const ghLink = $("link-github-release");
    const zipLink = $("link-download-zip");
    const notesTitleEl = $("ver-notes-title");
    const notesBox = $("ver-release-notes");

    if (curEl) curEl.textContent = fmtVer(curVer);

    if (!data) {
      if (latestEl) latestEl.textContent = "检测中…";
      if (pubEl) pubEl.textContent = "";
      if (pillEl) {
        pillEl.className = "ver-status-pill is-idle";
        pillEl.textContent = "正在检查更新…";
      }
      return;
    }

    const releaseUrl = isSafeHttpUrl(data.release_url)
      ? data.release_url
      : "https://github.com/z992337385-byte/doubao2api/releases";
    if (ghLink) ghLink.href = releaseUrl;

    if (data.ok) {
      const latestText = data.latest_version ? fmtVer(data.latest_version) : fmtVer(curVer);
      if (latestEl) latestEl.textContent = latestText;
      const pubText = fmtIsoLocal(data.published_at);
      if (pubEl) pubEl.textContent = pubText ? `发布于 ${pubText}` : "";

      if (pillEl) {
        if (data.has_update) {
          pillEl.className = "ver-status-pill is-update";
          pillEl.textContent = `有新版本 ${latestText}`;
        } else {
          pillEl.className = "ver-status-pill is-latest";
          pillEl.textContent = "已是最新版本";
        }
      }

      if (zipLink) {
        const assets = Array.isArray(data.assets) ? data.assets : [];
        const zipAsset = assets.find(
          (a) => a && typeof a.name === "string" && a.name.toLowerCase().endsWith(".zip") && isSafeHttpUrl(a.download_url)
        );
        if (zipAsset) {
          zipLink.href = zipAsset.download_url;
          const sizeStr = fmtBytes(zipAsset.size);
          zipLink.title = sizeStr ? `${zipAsset.name} (${sizeStr})` : zipAsset.name;
          zipLink.hidden = false;
        } else {
          zipLink.hidden = true;
        }
      }

      if (notesTitleEl) notesTitleEl.textContent = `${latestText} 更新说明`;
      if (notesBox) {
        const rendered = renderMarkdownSafe(data.release_notes);
        notesBox.innerHTML = rendered || `<div class="muted">该发行版本未提供更新说明，可点击「在 GitHub 查看」。</div>`;
      }
    } else {
      if (latestEl) latestEl.textContent = "暂未获取";
      if (pubEl) pubEl.textContent = "";
      if (pillEl) {
        pillEl.className = "ver-status-pill is-error";
        pillEl.textContent = data.error || "检查更新失败，请稍后重试";
      }
      if (zipLink) zipLink.hidden = true;
      if (notesTitleEl) notesTitleEl.textContent = `${fmtVer(curVer)} 更新说明`;
      if (notesBox) {
        notesBox.innerHTML = `<div class="muted">${esc(data.error || "无法获取更新说明")}，可点击「在 GitHub 查看」或稍后重试。</div>`;
      }
    }
  }

  async function checkUpdates(force = false, silent = false) {
    if (state.checkingUpdate) return;
    state.checkingUpdate = true;
    const btn = $("btn-check-update");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "检查中…";
    }
    try {
      const qs = force ? "?force=1" : "";
      const data = await api(`/api/admin/update/check${qs}`);
      state.updateInfo = data;
      renderUpdateState(data);
      if (!silent) {
        if (!data.ok) {
          toast(data.error || "检查更新失败", "warn");
        } else if (data.has_update) {
          toast(`发现新版本 ${fmtVer(data.latest_version)}`, "ok");
        } else {
          toast("当前已是最新版本", "ok");
        }
      }
    } catch (err) {
      const fallback = {
        ok: false,
        current_version: (state.overview && state.overview.version) || "0.2.1",
        latest_version: "",
        has_update: false,
        release_url: "https://github.com/z992337385-byte/doubao2api/releases",
        release_notes: "",
        assets: [],
        error: `检查更新失败：${err.message}`,
      };
      state.updateInfo = fallback;
      renderUpdateState(fallback);
      if (!silent) toast(fallback.error, "warn");
    } finally {
      state.checkingUpdate = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = "检查更新";
      }
    }
  }

  async function loadVersion() {
    if (state.updateInfo) {
      renderUpdateState(state.updateInfo);
    } else {
      checkUpdates(false, true);
    }
    try {
      const v = await api("/api/admin/version");
      $("version-info-box").innerHTML = `
        <table class="table">
          <tbody>
            <tr><td style="width:180px;" class="muted">软件版本</td><td class="mono"><b>Doubao2API v${esc(v.version)}</b></td></tr>
            <tr><td class="muted">监听地址</td><td class="mono">${esc(v.listen.base_url)}</td></tr>
            <tr><td class="muted">Python 运行环境</td><td class="mono">Python ${esc(v.python)} (${esc(v.platform)})</td></tr>
            <tr><td class="muted">工作目录</td><td class="mono">${esc(v.workspace)}</td></tr>
            <tr><td class="muted">内置 Camoufox 浏览器</td><td>${v.camoufox_present ? '<span class="badge badge-ok">已就绪</span>' : '<span class="badge badge-err">未找到</span>'} <span class="mono muted" style="font-size:12px;">${esc(v.camoufox_path)}</span></td></tr>
            <tr><td class="muted">配置文件路径</td><td class="mono">${esc(v.config_path)}</td></tr>
            <tr><td class="muted">登录态缓存文件</td><td class="mono">${esc(v.session_path)}</td></tr>
            <tr><td class="muted">日志与统计目录</td><td class="mono">${esc(v.log_dir)}  |  ${esc(v.data_dir)}</td></tr>
          </tbody>
        </table>`;
    } catch (err) {
      $("version-info-box").textContent = `读取失败: ${err.message}`;
    }
  }

  // ---------------- Public Action Handlers ----------------

  window.__ui = {
    async extractSession() {
      $("acc-dropdown").classList.remove("open");
      toast("正在从豆包桌面客户端提取 Cookie…", "warn");
      try {
        await api("/api/admin/account/refresh", {
          method: "POST",
          body: JSON.stringify({ restart_worker: true }),
        });
        toast("提取成功，正在重启内置浏览器加载新登录态", "ok");
        await pollOverview();
        loadAccount();
      } catch (err) {
        toast(`提取失败: ${err.message}`, "err");
      }
    },

    openImport() {
      $("acc-dropdown").classList.remove("open");
      $("modal-import").classList.add("open");
    },

    async restartWorker() {
      try {
        await api("/api/admin/worker/restart", { method: "POST" });
        toast("正在重启内置浏览器…", "ok");
        $("cfg-banner").innerHTML = "";
        setTimeout(pollOverview, 400);
      } catch (err) {
        toast(`重启失败: ${err.message}`, "err");
      }
    },

    async toggleModel(modelId, enabled) {
      try {
        const res = await api("/api/admin/models/toggle", {
          method: "POST",
          body: JSON.stringify({ model_id: modelId, enabled }),
        });
        state.models = res.models || [];
        toast(`模型 ${modelId} 已${enabled ? "启用" : "停用"}`, "ok");
        renderModels();
        syncModelDropdowns();
        pollOverview();
      } catch (err) {
        toast(`操作失败: ${err.message}`, "err");
        loadModels();
      }
    },

    async setDefaultModel(modelId) {
      try {
        const res = await api("/api/admin/models/default", {
          method: "POST",
          body: JSON.stringify({ model_id: modelId }),
        });
        state.models = res.models || [];
        state.defaultImageModel = res.default_image_model;
        toast(`已将 ${modelId} 设为默认生图模型`, "ok");
        renderModels();
        pollOverview();
      } catch (err) {
        toast(`设置失败: ${err.message}`, "err");
      }
    },

    async clearCooldown() {
      try {
        await api("/api/admin/cooldown/clear", { method: "POST" });
        toast("已解除风控冷却", "ok");
        state.lastRequestsSig = "";
        loadRequests();
        pollOverview();
      } catch (err) {
        toast(`解除冷却失败: ${err.message}`, "err");
      }
    },

    async clearFreeQuota() {
      try {
        await api("/api/admin/quota/clear", { method: "POST" });
        toast("已清除今日免费额度耗尽标记", "ok");
        state.lastRequestsSig = "";
        loadRequests();
        pollOverview();
      } catch (err) {
        toast(`清除标记失败: ${err.message}`, "err");
      }
    },

    gotoTab(tab) {
      switchTab(tab);
    },

    openReqDetail(reqId) {
      // Do not open modal if the user just finished highlighting text in the row.
      const sel = window.getSelection ? window.getSelection().toString() : "";
      if (sel) return;
      const r = state.recentById[reqId];
      if (!r) return;
      state.detailPromptText = r.prompt_full || r.prompt_preview || "";
      $("req-detail-title").textContent = `请求详情 #${r.id}`;
      const metaItems = [
        `模型：${r.model || "-"}（${r.kind || "-"}）`,
        `比例：${r.ratio || "auto"}`,
        `通道：${r.transport || "-"}`,
        `状态：${r.status} (HTTP ${r.http_status})`,
        `耗时：${r.duration_s}s`,
        `时间：${r.started_time || "-"} → ${r.finished_time || "-"}`,
      ];
      const errFull = r.error_full || r.error || "";
      $("req-detail-body").innerHTML = `
        <div class="meta-chips mono">${metaItems.map((m) => `<span class="meta-chip">${esc(m)}</span>`).join("")}</div>
        <div>
          <div style="font-size:12.5px;font-weight:600;margin-bottom:5px;">原始提示词</div>
          <pre class="detail-pre">${esc(state.detailPromptText || "(空)")}</pre>
        </div>
        ${errFull ? `<div>
          <div style="font-size:12.5px;font-weight:600;color:var(--danger);margin-bottom:5px;">错误信息</div>
          <pre class="detail-pre" style="border-color:var(--danger-border);">${esc(errFull)}</pre>
        </div>` : ""}
      `;
      $("modal-req-detail").classList.add("open");
    },

    openLightbox(src, filename = "doubao.png") {
      $("lightbox-img").src = src;
      $("lightbox-download").href = src;
      $("lightbox-download").download = filename;
      $("modal-lightbox").classList.add("open");
    },
  };

  // ---------------- Wire Events ----------------

  function init() {
    applyTheme(state.theme);

    $("btn-theme").addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    $("btn-copy-console").addEventListener("click", () => {
      const url = resolvePublicOrigin(state.overview);
      copyText(url, `已复制控制台地址 ${url}`);
    });

    document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.goto));
    });

    $("btn-worker-toggle").addEventListener("click", async (e) => {
      const action = e.currentTarget.dataset.action || "stop";
      try {
        await api(`/api/admin/worker/${action}`, { method: "POST" });
        toast(action === "stop" ? "正在停止工作服务…" : "正在启动工作服务…", "ok");
        setTimeout(pollOverview, 350);
      } catch (err) {
        toast(`操作失败: ${err.message}`, "err");
      }
    });

    $("btn-worker-restart").addEventListener("click", () => window.__ui.restartWorker());

    // Logs
    $("btn-logs-clear").addEventListener("click", async () => {
      try {
        await api("/api/admin/logs/clear", { method: "POST" });
        state.allLogs = [];
        renderLogs();
      } catch (err) {
        toast(`清空日志失败: ${err.message}`, "err");
      }
    });
    ["log-search", "log-level", "log-source"].forEach((id) =>
      $(id).addEventListener("input", renderLogs)
    );

    // Account
    $("btn-acc-refresh-state").addEventListener("click", () => {
      pollOverview();
      loadAccount(true);
      toast("状态已刷新", "ok");
    });
    $("btn-acc-menu-trigger").addEventListener("click", (e) => {
      e.stopPropagation();
      $("acc-dropdown").classList.toggle("open");
    });
    document.addEventListener("click", () => $("acc-dropdown").classList.remove("open"));
    $("btn-acc-extract").addEventListener("click", () => window.__ui.extractSession());
    $("btn-acc-import-open").addEventListener("click", () => window.__ui.openImport());
    ["acc-filter", "acc-status-filter"].forEach((id) =>
      $(id).addEventListener("input", () => {
        if (state.accountData) renderAccount(state.accountData, true);
      })
    );

    // Import Modal
    const closeImport = () => $("modal-import").classList.remove("open");
    $("btn-import-close").addEventListener("click", closeImport);
    $("btn-import-cancel").addEventListener("click", closeImport);
    $("modal-import").addEventListener("click", (e) => {
      if (e.target === $("modal-import")) closeImport();
    });
    $("btn-import-submit").addEventListener("click", async () => {
      const raw = $("import-cookie-text").value.trim();
      if (!raw) {
        toast("请先粘贴 Cookie 内容", "warn");
        return;
      }
      try {
        await api("/api/admin/account/import", {
          method: "POST",
          body: JSON.stringify({ raw, restart_worker: true }),
        });
        $("import-cookie-text").value = "";
        closeImport();
        toast("Cookie 导入成功，正在重启浏览器", "ok");
        await pollOverview();
        loadAccount(true);
      } catch (err) {
        toast(err.message, "err");
      }
    });

    // Access
    $("btn-copy-v1").addEventListener("click", () => copyText($("acc-v1-url").textContent));
    const btnCopyImgUrl = $("btn-copy-img-url");
    if (btnCopyImgUrl) {
      btnCopyImgUrl.addEventListener("click", () =>
        copyText($("acc-img-url").textContent, "生图接口地址已复制")
      );
    }
    const btnToggleMask = $("btn-toggle-key-mask");
    if (btnToggleMask) {
      btnToggleMask.addEventListener("click", () => {
        state.revealApiKey = !state.revealApiKey;
        renderAccess();
      });
    }
    const btnCopyKey = $("btn-copy-key");
    if (btnCopyKey) {
      btnCopyKey.addEventListener("click", () => {
        const key = (state.overview && state.overview.config && state.overview.config.api_key) || "";
        if (key) copyText(key, "API Key 已复制");
      });
    }
    $("btn-copy-snippet").addEventListener("click", () => copyText($("snippet-box").textContent, "示例代码已复制"));
    document.querySelectorAll("#snippet-tabs .sub-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        document.querySelectorAll("#snippet-tabs .sub-tab").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        state.activeSnippet = tab.dataset.snip;
        renderAccess();
      });
    });

    // Models
    $("btn-models-refresh").addEventListener("click", loadModels);
    ["models-search", "models-kind"].forEach((id) =>
      $(id).addEventListener("input", renderModels)
    );

    // Requests
    $("btn-req-refresh").addEventListener("click", loadRequests);
    $("btn-req-clear-history").addEventListener("click", async () => {
      try {
        await api("/api/admin/requests/clear", { method: "POST" });
        toast("历史请求记录已清空", "ok");
        state.lastRequestsSig = "";
        loadRequests();
      } catch (err) {
        toast(`清空记录失败: ${err.message}`, "err");
      }
    });

    // Usage
    $("btn-usage-refresh").addEventListener("click", loadUsage);
    $("btn-usage-reset").addEventListener("click", async () => {
      if (!confirm("确定要清空所有历史用量统计吗？")) return;
      try {
        const res = await api("/api/admin/usage/reset", { method: "POST" });
        renderUsage(res);
        toast("用量统计已重置", "ok");
      } catch (err) {
        toast(`重置失败: ${err.message}`, "err");
      }
    });

    // Config
    $("btn-cfg-reload").addEventListener("click", loadConfigForm);
    $("btn-cfg-save").addEventListener("click", saveConfigForm);
    const btnClearPwd = $("btn-clear-admin-pwd");
    if (btnClearPwd) {
      btnClearPwd.addEventListener("click", () => {
        state.clearAdminPassword = !state.clearAdminPassword;
        $("cfg-admin-pwd").value = "";
        btnClearPwd.textContent = state.clearAdminPassword ? "取消清除" : "清除密码";
        toast(state.clearAdminPassword ? "点击“保存配置”后将清除管理密码" : "已取消清除管理密码", "warn");
      });
    }
    $("cfg-admin-pwd").addEventListener("input", () => {
      if ($("cfg-admin-pwd").value.trim()) {
        state.clearAdminPassword = false;
        if (btnClearPwd) btnClearPwd.textContent = "清除密码";
      }
    });
    $("btn-gen-key").addEventListener("click", () => {
      const rand = Array.from(crypto.getRandomValues(new Uint8Array(16)))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
      $("cfg-apikey").value = `sk-db-${rand}`;
    });

    // Playground
    $("pg-mode-img").addEventListener("click", () => {
      $("pg-mode-img").classList.add("btn-primary");
      $("pg-mode-chat").classList.remove("btn-primary");
      $("pg-pane-img").style.display = "grid";
      $("pg-pane-chat").style.display = "none";
    });
    $("pg-mode-chat").addEventListener("click", () => {
      $("pg-mode-chat").classList.add("btn-primary");
      $("pg-mode-img").classList.remove("btn-primary");
      $("pg-pane-img").style.display = "none";
      $("pg-pane-chat").style.display = "block";
    });
    $("pg-mode-img").classList.add("btn-primary");

    $("pg-img-model").addEventListener("change", (e) => {
      $("pg-effort-wrap").style.display = e.target.value === "work" ? "flex" : "none";
    });
    document.querySelectorAll(".chip[data-sample]").forEach((chip) => {
      chip.addEventListener("click", () => {
        $("pg-img-prompt").value = chip.dataset.sample;
      });
    });
    $("btn-pg-draw").addEventListener("click", runPlaygroundDraw);
    const btnPgDrawCancel = $("btn-pg-draw-cancel");
    if (btnPgDrawCancel) {
      btnPgDrawCancel.addEventListener("click", () => {
        if (state.drawAbort) state.drawAbort.abort();
      });
    }

    $("btn-pg-chat-send").addEventListener("click", runPlaygroundChat);
    const btnPgChatCancel = $("btn-pg-chat-cancel");
    if (btnPgChatCancel) {
      btnPgChatCancel.addEventListener("click", () => {
        if (state.chatAbort) state.chatAbort.abort();
      });
    }
    $("pg-chat-input").addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        runPlaygroundChat();
      }
    });
    $("btn-pg-chat-clear").addEventListener("click", () => {
      if (state.chatAbort) state.chatAbort.abort();
      state.chatHistory = [];
      $("pg-chat-box").innerHTML = `<div class="chat-msg assistant">对话已清空，发一句话开始新测试吧。</div>`;
    });

    // Version & Updates
    const btnCheckUpdate = $("btn-check-update");
    if (btnCheckUpdate) {
      btnCheckUpdate.addEventListener("click", () => checkUpdates(true, false));
    }

    // Request Detail Modal
    const closeReqDetail = () => $("modal-req-detail").classList.remove("open");
    $("btn-req-detail-close").addEventListener("click", closeReqDetail);
    $("btn-req-detail-ok").addEventListener("click", closeReqDetail);
    $("modal-req-detail").addEventListener("click", (e) => {
      if (e.target === $("modal-req-detail")) closeReqDetail();
    });
    $("btn-req-detail-copy").addEventListener("click", () => {
      if (state.detailPromptText) copyText(state.detailPromptText, "原始提示词已复制");
    });

    // Admin Auth Modal (LAN)
    const submitAdminAuth = async () => {
      const token = ($("admin-auth-input").value || "").trim();
      if (!token) {
        toast("请输入管理密码或 API Key", "warn");
        return;
      }
      state.adminToken = token;
      sessionStorage.setItem("db2api_admin_token", token);
      try {
        await api("/api/admin/overview");
        $("admin-auth-input").value = "";
        $("modal-admin-auth").classList.remove("open");
        toast("管理鉴权通过", "ok");
        pollOverview().then(() => refreshCurrentTab());
      } catch (err) {
        state.adminToken = "";
        sessionStorage.removeItem("db2api_admin_token");
        toast(`鉴权失败: ${err.message}`, "err");
      }
    };
    $("btn-admin-auth-submit").addEventListener("click", submitAdminAuth);
    $("admin-auth-input").addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter") submitAdminAuth();
    });

    // Lightbox & global Escape dismissal
    const closeLightbox = () => $("modal-lightbox").classList.remove("open");
    $("lightbox-close").addEventListener("click", closeLightbox);
    $("modal-lightbox").addEventListener("click", (e) => {
      if (e.target === $("modal-lightbox")) closeLightbox();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      $("acc-dropdown").classList.remove("open");
      if ($("modal-lightbox").classList.contains("open")) {
        closeLightbox();
      } else if ($("modal-req-detail").classList.contains("open")) {
        closeReqDetail();
      } else if ($("modal-import").classList.contains("open")) {
        closeImport();
      }
    });

    // Initial load & non-overlapping visibility-aware background polling
    pollOverview().then(() => {
      if (state.activeTab !== "account" && state.activeTab !== "models") {
        loadModels();
      }
      switchTab(state.activeTab);
    });
    if (state.activeTab !== "logs") {
      pollLogs(false);
    }
    checkUpdates(false, true);

    const runPollTick = async () => {
      if (!document.hidden) {
        const tasks = [pollOverview()];
        if (state.activeTab === "logs" && !state.logStream) tasks.push(pollLogs(true));
        if (state.activeTab === "requests") tasks.push(loadRequests());
        if (state.activeTab === "account") tasks.push(loadAccount(false));
        await Promise.allSettled(tasks);
      }
      state.pollTimer = setTimeout(runPollTick, 2400);
    };
    state.pollTimer = setTimeout(runPollTick, 2400);

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        disconnectLogStream();
        return;
      }
      pollOverview();
      if (state.activeTab === "logs") {
        pollLogs(true);
        connectLogStream();
      } else if (state.activeTab === "requests") {
        loadRequests();
      } else if (state.activeTab === "account") {
        loadAccount(false);
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();

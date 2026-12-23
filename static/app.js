(() => {
  "use strict";

  const MAX_LOG_ENTRIES = 900;
  const DEFAULT_API_TIMEOUT_MS = 15000;
  const SSE_BACKOFF_MS = [2000, 4000, 8000, 30000];
  const ALLOWED_IMG_MIME_RE = /^image\/(png|jpeg|webp|gif|avif)$/;
  const DEFAULT_REPO_URL = "https://github.com/z992337385-byte/doubao2api";
  const DEFAULT_PG_IMG_PLACEHOLDER = `<div class="muted" style="padding:60px 20px;text-align:center;">在左侧选好模型和比例后点击“开始生成图片”，生成的图片会直接显示在这里（点击图片可放大查看原图或保存）。</div>`;

  const RATIO_LABELS = {
    auto: "自动 (auto)",
    "1:1": "1:1 方形",
    "16:9": "16:9 横屏宽画幅",
    "9:16": "9:16 竖屏手机壁纸",
    "4:3": "4:3 标准横图",
    "3:4": "3:4 标准竖图",
    "3:2": "3:2 摄影横图",
    "2:3": "2:3 摄影竖图",
    "21:9": "21:9 电影超宽屏",
    "9:21": "9:21 超长竖屏",
  };

  const FORCE_RATIO_LABELS = {
    "": "跟随调用方请求（不覆盖）",
    "3:4": "3:4 竖图（适合阅读页 / 竖版漫画，画面显大）",
    "2:3": "2:3 竖图（长竖版漫画）",
    "9:16": "9:16 手机竖屏",
    "9:21": "9:21 超长竖屏",
    "1:1": "1:1 方形",
    "4:3": "4:3 标准横图",
    "3:2": "3:2 摄影横图",
    "16:9": "16:9 宽屏横图",
    "21:9": "21:9 超宽电影屏",
    auto: "auto（由豆包自动决定）",
  };

  const EFFORT_LABELS = {
    low: "low 低档（最快，约 30 秒）",
    medium: "medium 中档（约 54 秒）",
    high: "high 高档",
    extra_high: "extra_high 极高档",
    max: "max 最高档",
  };

  const state = {
    activeTab: localStorage.getItem("db2api_tab") || "account",
    theme: localStorage.getItem("db2api_theme") || "light",
    adminToken: sessionStorage.getItem("db2api_admin_token") || "",
    authStatus: null,
    authBlocked: false,
    revealApiKey: false,
    fullApiKey: "",
    fullApiKeyLoaded: false,
    fullApiKeyKeySig: "",
    overview: null,
    meta: {
      version: "0.2.1",
      repo_url: DEFAULT_REPO_URL,
      max_image_n: 4,
      supported_ratios: null,
      effort_levels: null,
    },
    accountData: null,
    models: [],
    defaultImageModel: "seedream-5.5",
    togglingModels: new Set(),
    lastLogSeq: 0,
    allLogs: [],
    logStream: null,
    logSseTimer: null,
    logSseBackoffIdx: 0,
    activeSnippet: "client",
    chatHistory: [],
    drawing: false,
    chatting: false,
    drawAbort: null,
    chatAbort: null,
    galleryObjectUrls: [],
    adminPasswordSet: false,
    clearAdminPassword: false,
    configDirty: false,
    cfgBannerSig: "",
    pollTimer: null,
    updateInfo: null,
    checkingUpdate: false,
    recentById: {},
    detailPromptText: "",
    lastAccountSig: "",
    lastRequestsSig: "",
    cooldownBannerMode: "",
    cooldownBannerReason: "",
    quotaBannerSig: "",
    inflight: {},
    reqSeq: {},
    lastModalTrigger: null,
  };

  const $ = (id) => document.getElementById(id);

  function nextSeq(key) {
    state.reqSeq[key] = (state.reqSeq[key] || 0) + 1;
    return state.reqSeq[key];
  }

  function isCurrentSeq(key, seq) {
    return state.reqSeq[key] === seq;
  }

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

  function sanitizeImageMime(rawMime) {
    if (!rawMime) return "image/png";
    const m = String(rawMime).trim().toLowerCase();
    return ALLOWED_IMG_MIME_RE.test(m) ? m : null;
  }

  function mimeToExt(mime) {
    if (mime === "image/webp") return "webp";
    if (mime === "image/jpeg") return "jpg";
    if (mime === "image/gif") return "gif";
    if (mime === "image/avif") return "avif";
    return "png";
  }

  function b64ToBlob(b64, mime) {
    const clean = String(b64 || "").replace(/\s+/g, "");
    const binary = atob(clean);
    const len = binary.length;
    const bytes = new Uint8Array(len);
    for (let i = 0; i < len; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    return new Blob([bytes], { type: mime });
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeSafeHttpUrl(rawUrl) {
    const s = String(rawUrl || "").trim();
    if (!s || /[\u0000-\u001f\u007f\s"'<>`]/.test(s)) return null;
    try {
      const parsed = new URL(s);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
      return parsed.href;
    } catch {
      return null;
    }
  }

  function isSafeHttpUrl(url) {
    return normalizeSafeHttpUrl(url) !== null;
  }

  function isSafeLightboxSrc(src) {
    const s = String(src || "").trim();
    if (!s) return false;
    if (s.startsWith("blob:")) {
      return state.galleryObjectUrls.includes(s);
    }
    return isSafeHttpUrl(s);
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
    if (!stack) return;
    const text = String(msg);
    const existing = Array.from(stack.children).find(
      (node) => node.dataset.msg === text && node.dataset.kind === kind
    );
    const scheduleDismiss = (node) => {
      if (node._hideTimer) clearTimeout(node._hideTimer);
      if (node._removeTimer) clearTimeout(node._removeTimer);
      node._hideTimer = setTimeout(() => {
        node.style.opacity = "0";
        node._removeTimer = setTimeout(() => node.remove(), 220);
      }, 3400);
    };
    if (existing) {
      if (existing._hideTimer) clearTimeout(existing._hideTimer);
      if (existing._removeTimer) clearTimeout(existing._removeTimer);
      existing.style.opacity = "1";
      scheduleDismiss(existing);
      return;
    }
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.dataset.msg = text;
    el.dataset.kind = kind;
    el.textContent = text;
    stack.appendChild(el);
    scheduleDismiss(el);
  }

  async function copyText(text, label = "已复制到剪贴板", kind = "ok") {
    const val = String(text ?? "");
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(val);
        toast(label, kind);
        return true;
      }
      throw new Error("clipboard unavailable");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = val;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "0";
      ta.style.left = "0";
      ta.style.opacity = "0";
      ta.style.pointerEvents = "none";
      document.body.appendChild(ta);
      let ok = false;
      try {
        ta.focus({ preventScroll: true });
        ta.select();
        ok = Boolean(document.execCommand && document.execCommand("copy"));
      } catch {
        ok = false;
      } finally {
        ta.remove();
      }
      if (ok) {
        toast(label, kind);
      } else {
        toast("复制失败，请手动选中复制", "warn");
      }
      return ok;
    }
  }

  async function withBusy(btn, fn, busyText = "") {
    if (btn && btn.dataset.busy === "1") return;
    const hadBusyText = Boolean(btn && busyText);
    const prevText = hadBusyText ? btn.textContent : "";
    if (btn) {
      btn.dataset.busy = "1";
      btn.disabled = true;
      if (hadBusyText) btn.textContent = busyText;
    }
    try {
      return await fn();
    } finally {
      if (btn) {
        delete btn.dataset.busy;
        if (hadBusyText) btn.textContent = prevText;
        btn.disabled = btn.dataset.forceDisabled === "1";
      }
    }
  }

  function openModal(backdropId, focusId) {
    const backdrop = $(backdropId);
    if (!backdrop) return;
    if (!backdrop.classList.contains("open")) {
      state.lastModalTrigger = document.activeElement;
    }
    backdrop.classList.add("open");
    if (focusId) {
      requestAnimationFrame(() => {
        const target = $(focusId);
        if (target && !target.disabled && typeof target.focus === "function") {
          target.focus();
        }
      });
    }
  }

  function closeModal(backdropId) {
    const backdrop = $(backdropId);
    if (!backdrop) return;
    backdrop.classList.remove("open");
    const anyOpen = document.querySelector(".modal-backdrop.open");
    if (!anyOpen && state.lastModalTrigger && document.contains(state.lastModalTrigger)) {
      try {
        state.lastModalTrigger.focus();
      } catch {
        /* ignore */
      }
      state.lastModalTrigger = null;
    }
  }

  function revokeGalleryObjectUrls() {
    if (!state.galleryObjectUrls.length) return;
    const lightboxImg = $("lightbox-img");
    if (lightboxImg && state.galleryObjectUrls.includes(lightboxImg.src)) {
      closeLightbox();
    }
    for (const url of state.galleryObjectUrls) {
      try {
        URL.revokeObjectURL(url);
      } catch {
        /* ignore */
      }
    }
    state.galleryObjectUrls = [];
  }

  function closeLightbox() {
    closeModal("modal-lightbox");
    const img = $("lightbox-img");
    const dl = $("lightbox-download");
    if (img) {
      img.src = "";
      img.removeAttribute("src");
    }
    if (dl) {
      dl.removeAttribute("href");
    }
  }

  function openLightbox(src, filename = "doubao.png") {
    if (!isSafeLightboxSrc(src)) {
      toast("图片地址无效或不安全，已拦截预览", "warn");
      return;
    }
    const safeName = String(filename || "doubao.png").replace(/[\\/:*?"<>|]+/g, "_");
    const img = $("lightbox-img");
    const dl = $("lightbox-download");
    if (img) img.src = src;
    if (dl) {
      dl.href = src;
      dl.download = safeName;
    }
    openModal("modal-lightbox", "lightbox-close");
  }

  function setSidebarStatus(text, className, subText) {
    const statusEl = $("sb-status-text");
    const subEl = $("sb-status-sub");
    const mobileEl = $("mobile-status-text");
    if (statusEl) {
      statusEl.textContent = text;
      statusEl.className = className;
    }
    if (subEl && subText !== undefined) {
      subEl.textContent = subText;
    }
    if (mobileEl) {
      mobileEl.textContent = text;
      mobileEl.className = className;
    }
  }

  function applyAuthModalCopy(authStatus, errMsg = "") {
    const desc = $("admin-auth-desc");
    const input = $("admin-auth-input");
    const submitBtn = $("btn-admin-auth-submit");
    const hasPwd = Boolean(authStatus && authStatus.has_admin_password);
    const canKey = Boolean(authStatus && authStatus.can_use_api_key);
    let text = "当前正在通过非本机地址访问控制台，请输入在“服务配置”中设置的管理密码：";
    let placeholder = "请输入管理密码";
    if (authStatus && !hasPwd && !canKey) {
      text = "当前正在通过非本机地址访问控制台，但尚未设置管理密码。请先在本机 (127.0.0.1) 打开“服务配置”设置管理密码后再远程访问。";
      placeholder = "请先在本机设置管理密码";
    } else if (!hasPwd && canKey) {
      text = "当前正在通过非本机地址访问控制台，请输入管理密码或 API Key：";
      placeholder = "请输入管理密码或 API Key";
    }
    if (errMsg) {
      text += `（${errMsg}）`;
    }
    if (desc) desc.textContent = text;
    if (input) input.placeholder = placeholder;
    if (submitBtn) submitBtn.disabled = false;
  }

  function enterAuthRequiredState(authStatus, reason = "") {
    state.authBlocked = true;
    stopPolling();
    disconnectLogStream(true);
    setSidebarStatus("需要鉴权", "status-text starting", "请先验证管理密码");
    applyAuthModalCopy(authStatus || state.authStatus, reason);
    openModal("modal-admin-auth", "admin-auth-input");
  }

  async function api(path, opts = {}) {
    const {
      timeoutMs = DEFAULT_API_TIMEOUT_MS,
      signal: externalSignal,
      suppressAuthModal = false,
      headers: customHeaders,
      ...fetchOpts
    } = opts;

    const headers = { "Content-Type": "application/json", ...(customHeaders || {}) };
    if (path.startsWith("/api/admin/") && state.adminToken && !headers["X-Admin-Token"]) {
      headers["X-Admin-Token"] = state.adminToken;
    }

    const controller = new AbortController();
    let timedOut = false;
    let timer = null;
    const onExternalAbort = () => controller.abort();
    if (externalSignal) {
      if (externalSignal.aborted) {
        controller.abort();
      } else {
        externalSignal.addEventListener("abort", onExternalAbort, { once: true });
      }
    }
    if (timeoutMs > 0) {
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs);
    }

    try {
      const resp = await fetch(path, { ...fetchOpts, headers, signal: controller.signal });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const msg = data.detail || (data.error && data.error.message) || `HTTP ${resp.status}`;
        const err = new Error(msg);
        err.status = resp.status;
        err.isAuthError = path.startsWith("/api/admin/") && (resp.status === 401 || resp.status === 403);
        if (err.isAuthError && !suppressAuthModal) {
          enterAuthRequiredState(state.authStatus, msg);
        }
        throw err;
      }
      return data;
    } catch (err) {
      if (timedOut) {
        const tErr = new Error("请求超时，请检查本地服务响应");
        tErr.isTimeout = true;
        throw tErr;
      }
      throw err;
    } finally {
      if (timer) clearTimeout(timer);
      if (externalSignal) {
        externalSignal.removeEventListener("abort", onExternalAbort);
      }
    }
  }

  // ---------------- Theme, Mobile Drawer & Navigation ----------------

  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    localStorage.setItem("db2api_theme", state.theme);
    const moon = $("icon-moon");
    const sun = $("icon-sun");
    const btn = $("btn-theme");
    const isDark = state.theme === "dark";
    if (moon) moon.style.display = isDark ? "none" : "block";
    if (sun) sun.style.display = isDark ? "block" : "none";
    if (btn) {
      const label = isDark ? "切换为浅色外观" : "切换为深色外观";
      btn.title = label;
      btn.setAttribute("aria-label", label);
    }
  }

  function setMobileSidebarOpen(open) {
    const sidebar = $("app-sidebar");
    const backdrop = $("sidebar-backdrop");
    const btn = $("btn-mobile-menu");
    if (sidebar) sidebar.classList.toggle("open", open);
    if (backdrop) backdrop.classList.toggle("open", open);
    if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false");
  }

  function switchTab(tab) {
    const prevTab = state.activeTab;
    if (prevTab === "playground" && tab !== "playground" && state.galleryObjectUrls.length) {
      revokeGalleryObjectUrls();
      const box = $("pg-img-result");
      if (box && !state.drawing) {
        box.innerHTML = DEFAULT_PG_IMG_PLACEHOLDER;
        const timerEl = $("pg-img-timer");
        if (timerEl) timerEl.textContent = "准备就绪";
      }
    }

    state.activeTab = tab;
    localStorage.setItem("db2api_tab", tab);
    document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    });
    document.querySelectorAll(".view-pane").forEach((pane) => {
      pane.classList.toggle("active", pane.id === `view-${tab}`);
    });
    setMobileSidebarOpen(false);
    refreshCurrentTab();
  }

  function refreshCurrentTab() {
    if (state.authBlocked) return;
    if (state.activeTab !== "logs") {
      disconnectLogStream(false);
    }
    switch (state.activeTab) {
      case "logs":
        if (state.allLogs.length > 0 && state.lastLogSeq > 0) {
          renderLogs();
          pollLogs(true, { connectAfter: true });
        } else {
          pollLogs(false, { connectAfter: true });
        }
        break;
      case "account":
        loadAccount(true, { force: true });
        break;
      case "access":
        Promise.allSettled([
          !state.models.length ? loadModels({ force: true }) : Promise.resolve(),
          ensureFullApiKey(true),
        ]).then(() => renderAccess());
        break;
      case "models":
        loadModels({ force: true });
        break;
      case "requests":
        loadRequests({ force: true });
        break;
      case "usage":
        loadUsage({ force: true });
        break;
      case "config":
        if (!state.configDirty) {
          loadConfigForm({ force: true });
        } else {
          renderConfigRestartBanner();
        }
        break;
      case "playground":
        syncPlaygroundMeta();
        ensureFullApiKey(true);
        break;
      case "version":
        loadVersion({ force: true });
        break;
    }
  }

  // ---------------- Metadata & Full API Key Helpers ----------------

  function hasConfiguredApiKey() {
    const cfg = state.overview && state.overview.config;
    if (cfg && typeof cfg.has_api_key === "boolean") return cfg.has_api_key;
    if (cfg && (cfg.api_key || cfg.api_key_masked)) return true;
    return Boolean(state.fullApiKey);
  }

  function getMaskedApiKey() {
    const cfg = state.overview && state.overview.config;
    if (cfg && cfg.api_key_masked) return cfg.api_key_masked;
    if (state.fullApiKey) return maskSecret(state.fullApiKey);
    if (cfg && cfg.api_key) return maskSecret(cfg.api_key);
    return "";
  }

  async function ensureFullApiKey(silent = true) {
    if (!hasConfiguredApiKey()) {
      state.fullApiKey = "";
      state.fullApiKeyLoaded = true;
      return "";
    }
    if (state.fullApiKeyLoaded && state.fullApiKey) {
      return state.fullApiKey;
    }
    if (state.inflight.fullApiKey) {
      return state.inflight.fullApiKey;
    }
    const p = api("/api/admin/config")
      .then((res) => {
        const key = (res && res.config && res.config.api_key) || "";
        state.fullApiKey = key;
        state.fullApiKeyLoaded = true;
        return key;
      })
      .catch((err) => {
        if (!silent && !err.isAuthError) {
          toast(`读取完整 API Key 失败: ${err.message}`, "warn");
        }
        return "";
      })
      .finally(() => {
        delete state.inflight.fullApiKey;
      });
    state.inflight.fullApiKey = p;
    return p;
  }

  function syncSelectOptions(selectEl, values, labelMap, extraFirst = null) {
    if (!selectEl || !Array.isArray(values) || !values.length) return;
    const desired = extraFirst !== null ? [extraFirst, ...values] : [...values];
    const currentValues = Array.from(selectEl.options).map((o) => o.value);
    if (
      currentValues.length === desired.length &&
      currentValues.every((v, idx) => v === String(desired[idx]))
    ) {
      return;
    }
    const prevVal = selectEl.value;
    selectEl.innerHTML = desired
      .map((val) => {
        const s = String(val);
        const lbl = labelMap[s] || s;
        return `<option value="${esc(s)}">${esc(lbl)}</option>`;
      })
      .join("");
    if (desired.map(String).includes(prevVal)) {
      selectEl.value = prevVal;
    }
  }

  function applyServerMeta(ov) {
    if (!ov) return;
    const meta = ov.meta || {};
    if (meta.version || ov.version) {
      state.meta.version = String(meta.version || ov.version);
    }
    if (meta.repo_url && isSafeHttpUrl(meta.repo_url)) {
      state.meta.repo_url = meta.repo_url.replace(/\/$/, "");
    }
    const verText = fmtVer(state.meta.version);
    const sbVer = $("sb-version");
    if (sbVer) sbVer.textContent = verText;
    const curVer = $("ver-current");
    if (curVer) curVer.textContent = verText;
    const ghLink = $("link-github-release");
    if (ghLink && (!state.updateInfo || !isSafeHttpUrl(state.updateInfo.release_url))) {
      ghLink.href = `${state.meta.repo_url}/releases`;
    }

    const maxN = Number(meta.max_image_n);
    if (Number.isInteger(maxN) && maxN >= 1 && maxN <= 10) {
      state.meta.max_image_n = maxN;
      const nSel = $("pg-img-n");
      if (nSel) {
        const vals = Array.from({ length: maxN }, (_, i) => String(i + 1));
        const labels = {};
        vals.forEach((v) => {
          labels[v] = `${v} 张`;
        });
        syncSelectOptions(nSel, vals, labels);
      }
    }

    if (Array.isArray(meta.supported_ratios) && meta.supported_ratios.length) {
      state.meta.supported_ratios = meta.supported_ratios;
      syncSelectOptions($("pg-img-size"), meta.supported_ratios, RATIO_LABELS);
      if (!state.configDirty) {
        syncSelectOptions($("cfg-force-ratio"), meta.supported_ratios, FORCE_RATIO_LABELS, "");
      }
    }

    if (Array.isArray(meta.effort_levels) && meta.effort_levels.length) {
      state.meta.effort_levels = meta.effort_levels;
      syncSelectOptions($("pg-img-effort"), meta.effort_levels, EFFORT_LABELS);
      if (!state.configDirty) {
        syncSelectOptions($("cfg-effort"), meta.effort_levels, EFFORT_LABELS);
      }
    }
  }

  function syncOverviewApiKeyState(ov) {
    const cfg = (ov && ov.config) || {};
    const keySig = `${Boolean(cfg.has_api_key)}|${cfg.api_key_masked || ""}|${cfg.api_key ? "plain" : ""}`;
    if (cfg.api_key) {
      state.fullApiKey = cfg.api_key;
      state.fullApiKeyLoaded = true;
      state.fullApiKeyKeySig = keySig;
    } else if (cfg.has_api_key === false) {
      state.fullApiKey = "";
      state.fullApiKeyLoaded = true;
      state.fullApiKeyKeySig = keySig;
    } else if (keySig !== state.fullApiKeyKeySig) {
      state.fullApiKey = "";
      state.fullApiKeyLoaded = false;
      state.fullApiKeyKeySig = keySig;
    }
  }

  // ---------------- Overview & Sidebar Status ----------------

  async function pollOverview({ force = false } = {}) {
    if (state.authBlocked) return false;
    if (!force && state.inflight.overview) return state.inflight.overview;
    const seq = nextSeq("overview");

    const p = api("/api/admin/overview")
      .then((ov) => {
        if (!isCurrentSeq("overview", seq)) return true;
        state.overview = ov;
        syncOverviewApiKeyState(ov);

        applyServerMeta(ov);
        renderSidebar(ov);
        if (state.activeTab === "access") renderAccess();
        if (state.activeTab === "playground") syncPlaygroundMeta();
        if (state.activeTab === "config") renderConfigRestartBanner();
        return true;
      })
      .catch((err) => {
        if (!isCurrentSeq("overview", seq)) return false;
        if (err && err.isAuthError) {
          return "auth_error";
        }
        setSidebarStatus("连接断开", "status-text error", "无法连接本地服务");
        return false;
      })
      .finally(() => {
        if (state.inflight.overview === p) delete state.inflight.overview;
      });
    state.inflight.overview = p;
    return p;
  }

  function renderSidebar(ov) {
    const w = ov.worker || {};
    const op = ov.worker_op;
    const toggleBtn = $("btn-worker-toggle");
    const restartBtn = $("btn-worker-restart");

    const activeCount = (ov.active_requests || []).length + (w.queue_depth || 0);
    const cd = ov.cooldown || {};
    const badge = $("nav-req-badge");
    if (badge) {
      if (cd.active) {
        badge.style.display = "inline-block";
        badge.textContent = `冷却 ${Math.ceil(cd.remaining_s)}s`;
      } else if (activeCount > 0) {
        badge.style.display = "inline-block";
        badge.textContent = String(activeCount);
      } else {
        badge.style.display = "none";
      }
    }

    const setBtnDisabled = (btn, forceDisabled) => {
      if (!btn) return;
      if (forceDisabled) {
        btn.dataset.forceDisabled = "1";
        btn.disabled = true;
      } else {
        delete btn.dataset.forceDisabled;
        btn.disabled = btn.dataset.busy === "1";
      }
    };

    if (op === "stopping") {
      setSidebarStatus("正在停止…", "status-text starting", "正在关闭内置浏览器");
      setBtnDisabled(toggleBtn, true);
      setBtnDisabled(restartBtn, true);
      return;
    }
    if (op === "restarting") {
      setSidebarStatus("重启中", "status-text starting", "正在重启内置浏览器…");
      setBtnDisabled(toggleBtn, false);
      setBtnDisabled(restartBtn, true);
      if (toggleBtn) {
        toggleBtn.textContent = "停止服务";
        toggleBtn.className = "btn btn-danger btn-full";
        toggleBtn.dataset.action = "stop";
      }
      return;
    }
    if (op === "starting" || w.state === "starting") {
      setSidebarStatus("启动中", "status-text starting", `正在预热浏览器 (${w.uptime_s || 0}s)`);
      setBtnDisabled(toggleBtn, false);
      setBtnDisabled(restartBtn, true);
      if (toggleBtn) {
        toggleBtn.textContent = "停止服务";
        toggleBtn.className = "btn btn-danger btn-full";
        toggleBtn.dataset.action = "stop";
      }
      return;
    }
    setBtnDisabled(restartBtn, false);
    if (w.ready) {
      setSidebarStatus(
        "运行中",
        "status-text ready",
        `标签页 ${w.tabs_open}/${w.tabs_target} · 执行中 ${w.tabs_busy}`
      );
      setBtnDisabled(toggleBtn, false);
      if (toggleBtn) {
        toggleBtn.textContent = "停止服务";
        toggleBtn.className = "btn btn-danger btn-full";
        toggleBtn.dataset.action = "stop";
      }
      return;
    }
    if (w.state === "crashed" || ov.boot_error) {
      setSidebarStatus(
        "异常待处理",
        "status-text error",
        ov.boot_error || w.last_error || "浏览器未就绪"
      );
      setBtnDisabled(toggleBtn, false);
      if (toggleBtn) {
        toggleBtn.textContent = "启动服务";
        toggleBtn.className = "btn btn-primary btn-full";
        toggleBtn.dataset.action = "start";
      }
      return;
    }
    setSidebarStatus("已停止", "status-text", "浏览器工作服务已关闭");
    setBtnDisabled(toggleBtn, false);
    if (toggleBtn) {
      toggleBtn.textContent = "启动服务";
      toggleBtn.className = "btn btn-primary btn-full";
      toggleBtn.dataset.action = "start";
    }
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
    if (q && !String(e.message || "").toLowerCase().includes(q) && !String(e.source || "").toLowerCase().includes(q)) {
      return false;
    }
    return true;
  }

  function appendLogEntries(entries) {
    if (!entries || !entries.length) return;
    const fresh = entries.filter((e) => e.seq > state.lastLogSeq);
    if (!fresh.length) return;

    state.allLogs.push(...fresh);
    if (state.allLogs.length > MAX_LOG_ENTRIES) {
      state.allLogs = state.allLogs.slice(-MAX_LOG_ENTRIES);
    }
    state.lastLogSeq = fresh[fresh.length - 1].seq;
    if (state.activeTab !== "logs") return;

    const box = $("log-container");
    if (!box || hasSelectionInside(box)) return;
    const matched = fresh.filter(logMatchesFilter);
    if (!matched.length) return;

    const placeholder = box.querySelector(".muted");
    if (placeholder) {
      box.innerHTML = "";
    }
    box.insertAdjacentHTML("beforeend", matched.map(formatLogLine).join(""));
    while (box.childElementCount > MAX_LOG_ENTRIES) {
      box.firstElementChild.remove();
    }
    if ($("log-autoscroll").checked) {
      box.scrollTop = box.scrollHeight;
    }
  }

  function clearLogSseTimer() {
    if (state.logSseTimer) {
      clearTimeout(state.logSseTimer);
      state.logSseTimer = null;
    }
  }

  function scheduleLogStreamReconnect() {
    if (
      state.logSseTimer ||
      document.hidden ||
      state.authBlocked ||
      state.activeTab !== "logs" ||
      state.adminToken ||
      typeof EventSource === "undefined"
    ) {
      return;
    }
    const delay = SSE_BACKOFF_MS[Math.min(state.logSseBackoffIdx, SSE_BACKOFF_MS.length - 1)];
    state.logSseBackoffIdx = Math.min(state.logSseBackoffIdx + 1, SSE_BACKOFF_MS.length - 1);
    state.logSseTimer = setTimeout(() => {
      state.logSseTimer = null;
      if (!document.hidden && !state.authBlocked && state.activeTab === "logs") {
        connectLogStream();
      }
    }, delay);
  }

  function connectLogStream() {
    if (
      state.logStream ||
      document.hidden ||
      state.authBlocked ||
      state.activeTab !== "logs" ||
      state.adminToken ||
      typeof EventSource === "undefined"
    ) {
      return;
    }
    clearLogSseTimer();
    try {
      const es = new EventSource(`/api/admin/logs/stream?since_seq=${state.lastLogSeq}`);
      es.onopen = () => {
        state.logSseBackoffIdx = 0;
      };
      es.onmessage = (ev) => {
        state.logSseBackoffIdx = 0;
        try {
          const payload = JSON.parse(ev.data);
          if (payload.reset) {
            state.allLogs = (payload.entries || []).slice(-MAX_LOG_ENTRIES);
            state.lastLogSeq = payload.latest_seq || 0;
            if (state.activeTab === "logs") renderLogs();
          } else if (payload.entries && payload.entries.length) {
            appendLogEntries(payload.entries);
          }
        } catch {
          /* ignore malformed SSE frame */
        }
      };
      es.onerror = () => {
        disconnectLogStream(false);
        scheduleLogStreamReconnect();
      };
      state.logStream = es;
    } catch {
      state.logStream = null;
      scheduleLogStreamReconnect();
    }
  }

  function disconnectLogStream(resetBackoff = false) {
    clearLogSseTimer();
    if (resetBackoff) {
      state.logSseBackoffIdx = 0;
    }
    if (state.logStream) {
      try {
        state.logStream.close();
      } catch {
        /* ignore */
      }
      state.logStream = null;
    }
  }

  async function pollLogs(incremental = true, { connectAfter = false, force = false } = {}) {
    if (state.authBlocked) return;
    if (!force && state.inflight.logs) return state.inflight.logs;
    const seq = nextSeq("logs");
    const since = incremental ? state.lastLogSeq : 0;

    const p = api(`/api/admin/logs?since_seq=${since}&limit=500`)
      .then((res) => {
        if (!isCurrentSeq("logs", seq)) return;
        const latestSeq = Number(res.latest_seq || 0);
        const serverReset = Boolean(res.reset) || (incremental && latestSeq < state.lastLogSeq);
        if (!incremental || serverReset) {
          state.allLogs = (res.entries || []).slice(-MAX_LOG_ENTRIES);
          state.lastLogSeq = latestSeq;
          if (state.activeTab === "logs") {
            renderLogs();
            if (serverReset) disconnectLogStream(true);
            connectLogStream();
          }
        } else {
          if (res.entries && res.entries.length) {
            appendLogEntries(res.entries);
          }
          state.lastLogSeq = Math.max(state.lastLogSeq, latestSeq);
          if (connectAfter && state.activeTab === "logs") {
            connectLogStream();
          }
        }
      })
      .catch(() => {
        if (connectAfter && state.activeTab === "logs" && !state.authBlocked) {
          scheduleLogStreamReconnect();
        }
      })
      .finally(() => {
        if (state.inflight.logs === p) delete state.inflight.logs;
      });
    state.inflight.logs = p;
    return p;
  }

  function renderLogs() {
    const box = $("log-container");
    if (!box) return;
    const filtered = state.allLogs.filter(logMatchesFilter).slice(-MAX_LOG_ENTRIES);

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

  async function loadAccount(includeModels = false, { force = false } = {}) {
    if (state.authBlocked) return false;
    if (!force && state.inflight.account) return state.inflight.account;
    const seq = nextSeq("account");

    const p = (async () => {
      try {
        if (includeModels || !state.models.length) {
          const [accData, modelsData] = await Promise.all([
            api("/api/admin/account"),
            api("/api/admin/models"),
          ]);
          if (!isCurrentSeq("account", seq)) return true;
          state.accountData = accData;
          state.models = modelsData.models || [];
          state.defaultImageModel = modelsData.default_image_model || "seedream-5.5";
          renderAccount(accData, false);
        } else {
          const accData = await api("/api/admin/account");
          if (!isCurrentSeq("account", seq)) return true;
          state.accountData = accData;
          renderAccount(accData, false);
        }
        return true;
      } catch (err) {
        if (isCurrentSeq("account", seq) && !err.isAuthError) {
          toast(`加载账户失败: ${err.message}`, "err");
        }
        return false;
      } finally {
        if (state.inflight.account === p) delete state.inflight.account;
      }
    })();
    state.inflight.account = p;
    return p;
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
      acc,
      w,
      enabledCount,
      filterQ,
      statusFilter,
      tabsTarget,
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
      const daysLeft = acc.days_left;
      const isExpired = Boolean(acc.is_expired || (daysLeft !== undefined && daysLeft !== null && daysLeft <= 0));
      const isReady = Boolean(w.ready && acc.has_sessionid && !isExpired);
      let badgeHtml = `<span class="badge badge-neutral">未启动</span>`;
      if (isExpired) {
        badgeHtml = `<span class="badge badge-err">Cookie 已过期</span>`;
      } else if (w.state === "starting") {
        badgeHtml = `<span class="badge badge-warn">预热中</span>`;
      } else if (isReady) {
        badgeHtml = acc.expiring_soon
          ? `<span class="badge badge-warn">即将过期</span>`
          : `<span class="badge badge-ok">就绪</span>`;
      } else if (w.state === "crashed") {
        badgeHtml = `<span class="badge badge-err">浏览器异常</span>`;
      }

      const srcLabel = acc.source === "import" ? "手动粘贴导入" : "豆包桌面客户端";
      const expText =
        daysLeft !== undefined && daysLeft !== null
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
              <button class="ghost-icon-btn" type="button" data-action="extract-session" title="从豆包桌面客户端提取 Cookie" aria-label="从豆包桌面客户端提取 Cookie">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
              </button>
              <button class="ghost-icon-btn" type="button" data-action="open-import" title="手动粘贴替换 Cookie" aria-label="手动粘贴替换 Cookie">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
              </button>
              <button class="ghost-icon-btn" type="button" data-action="restart-worker" title="重启内置浏览器" aria-label="重启内置浏览器">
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
        const slotReady = Boolean(w.ready && s.has_identity);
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
        ]
          .join(" ")
          .toLowerCase();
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

  function buildAccessSnippets(ov, keyValue) {
    const base = resolvePublicOrigin(ov);
    const v1 = `${base}/v1`;
    const disabledSet = getDisabledModelSet();
    const allImgCatalog = [
      ["seedream-5.5", "最新 Seedream 5.5，走每日免费额度"],
      ["seedream-5.0-pro", "Seedream 5.0 Pro 高画质版"],
      ["seedream-5.0-flash", "Seedream 5.0 快速版"],
      ["seedream-4.5", "Seedream 4.5 稳定经典版"],
      ["seedream-4.0", "Seedream 4.0 轻量版"],
      ["work", "工作模式智能体生图，消耗账号积分，不受每日免费次数限制"],
    ];
    const enabledImgList = allImgCatalog.filter(([id]) => !disabledSet.has(id));
    const enabledImgLines =
      enabledImgList.map(([id, desc]) => `  - ${id.padEnd(18, " ")}（${desc}）`).join("\n") ||
      "  - （所有生图模型均已停用，请在“模型目录”启用）";

    const enabledChatLines = [
      ["doubao", "支持流式输出 stream=true"],
      ["doubao-pro", "豆包对话兼容别名"],
      ["doubao-2.1-pro", "豆包 2.1 Pro 兼容别名"],
    ]
      .filter(([id]) => !disabledSet.has(id))
      .map(([id, desc]) => `  - ${id.padEnd(18, " ")}（${desc}）`)
      .join("\n") || "  - （所有对话模型均已停用，请在“模型目录”启用）";

    const defImg = (ov.config && ov.config.default_image_model) || state.defaultImageModel || "seedream-5.5";
    const sampleImgModel = !disabledSet.has(defImg)
      ? defImg
      : (enabledImgList[0] && enabledImgList[0][0]) || "seedream-5.5";

    return {
      client: `【Cherry Studio / NextChat / SillyTavern / OpenAI 兼容客户端】

API 类型 / 提供商 : OpenAI 兼容 (OpenAI Compatible)
API 地址 (Base URL): ${v1}
API 密钥 (API Key) : ${keyValue}

当前已启用的常用生图模型 ID:
${enabledImgLines}

当前已启用的对话模型 ID:
${enabledChatLines}`,

      "curl-img": `curl -X POST "${v1}/images/generations" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${keyValue}" \\
  -d '{
    "model": "${sampleImgModel}",
    "prompt": "一只戴着飞行员护目镜的柴犬坐在复古摩托跨斗里，日落海滨公路，写实摄影",
    "size": "16:9",
    "n": 1,
    "response_format": "b64_json"
  }'`,

      "curl-work": `curl -X POST "${v1}/images/generations" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${keyValue}" \\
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
    api_key="${keyValue}",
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
  }

  function renderAccess() {
    const ov = state.overview;
    if (!ov) return;
    const base = resolvePublicOrigin(ov);
    const v1 = `${base}/v1`;
    const hasKey = hasConfiguredApiKey();
    const maskedKey = getMaskedApiKey() || "****";
    const keyShown = hasKey
      ? state.revealApiKey && state.fullApiKey
        ? state.fullApiKey
        : maskedKey
      : "sk-doubao-local";

    $("acc-v1-url").textContent = v1;
    $("acc-img-url").textContent = `${base}/v1/images/generations`;
    const revealRow = $("acc-key-reveal-row");
    if (hasKey) {
      $("acc-key-status").textContent = "已启用密钥校验";
      $("acc-key-status").style.color = "var(--success)";
      const lenHint = state.fullApiKey ? `（长度 ${state.fullApiKey.length} 位）` : `（${maskedKey}）`;
      $("acc-key-hint").textContent = `客户端必须填写已配置的 API Key ${lenHint}`;
      if (revealRow) revealRow.style.display = "flex";
      const toggleBtn = $("btn-toggle-key-mask");
      if (toggleBtn) toggleBtn.textContent = state.revealApiKey ? "隐藏密钥" : "显示完整密钥";
    } else {
      $("acc-key-status").textContent = "免密模式（仅本机推荐）";
      $("acc-key-status").style.color = "var(--text)";
      $("acc-key-hint").textContent = "客户端随便填任意非空字符串（如 sk-doubao）即可通过";
      if (revealRow) revealRow.style.display = "none";
    }

    const snippets = buildAccessSnippets(ov, keyShown);
    $("snippet-box").textContent = snippets[state.activeSnippet] || snippets.client;
  }

  // ---------------- 4. 模型目录 ----------------

  function getDisabledModelSet() {
    if (state.models && state.models.length > 0) {
      return new Set(state.models.filter((m) => !m.enabled).map((m) => m.id));
    }
    return new Set(
      (state.overview && state.overview.config && state.overview.config.disabled_models) || []
    );
  }

  async function loadModels({ force = false } = {}) {
    if (state.authBlocked) return false;
    if (!force && state.inflight.models) return state.inflight.models;
    const seq = nextSeq("models");

    const p = api("/api/admin/models")
      .then((res) => {
        if (!isCurrentSeq("models", seq)) return true;
        state.models = res.models || [];
        state.defaultImageModel = res.default_image_model || state.defaultImageModel;
        if (state.overview && state.overview.config) {
          state.overview.config.disabled_models = state.models
            .filter((m) => !m.enabled)
            .map((m) => m.id);
          state.overview.config.default_image_model = state.defaultImageModel;
        }
        renderModels();
        syncModelDropdowns();
        if (state.activeTab === "access") renderAccess();
        return true;
      })
      .catch((err) => {
        if (isCurrentSeq("models", seq) && !err.isAuthError) {
          toast(`加载模型目录失败: ${err.message}`, "err");
        }
        return false;
      })
      .finally(() => {
        if (state.inflight.models === p) delete state.inflight.models;
      });
    state.inflight.models = p;
    return p;
  }

  function syncModelDropdowns() {
    const disabledSet = getDisabledModelSet();

    for (const selectId of ["pg-img-model", "cfg-def-model", "pg-chat-model"]) {
      const sel = $(selectId);
      if (!sel) continue;
      let firstEnabled = "";
      Array.from(sel.options).forEach((opt) => {
        if (!opt.dataset.baseLabel) opt.dataset.baseLabel = opt.textContent;
        const isDisabled = disabledSet.has(opt.value);
        opt.disabled = isDisabled && (selectId !== "cfg-def-model" || sel.value !== opt.value);
        opt.textContent = isDisabled ? `${opt.dataset.baseLabel}（已停用）` : opt.dataset.baseLabel;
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
        <button class="btn btn-sm" type="button" data-action="goto-tab" data-tab="config">去修改</button>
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
    if (!tbody) return;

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
        const aliases = (m.aliases || []).length ? `别名: ${(m.aliases || []).join(", ")}` : m.description;
        const defTag = m.is_default ? `<span class="badge badge-ok" style="margin-left:6px;">默认生图</span>` : "";
        const setDefBtn =
          (m.kind === "image" || m.kind === "work") && !m.is_default && m.enabled
            ? `<button class="btn btn-sm" type="button" data-action="set-default-model" data-model-id="${esc(m.id)}">设为默认</button>`
            : "";
        const isLockedDefault = Boolean(m.is_default && m.enabled);
        const isToggling = state.togglingModels.has(m.id);
        const switchDisabled = isLockedDefault || isToggling;
        const switchTitle = isLockedDefault
          ? "当前默认生图模型不可直接停用，请先将其他模型设为默认"
          : isToggling
            ? "正在更新模型状态…"
            : "启用或停用该模型";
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
              <label class="switch" title="${esc(switchTitle)}">
                <input type="checkbox" data-action="toggle-model" data-model-id="${esc(m.id)}" aria-label="启用或停用 ${esc(m.id)}" ${m.enabled ? "checked" : ""} ${switchDisabled ? "disabled" : ""} />
                <span class="slider"></span>
              </label>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  // ---------------- 5. 冷却与请求 ----------------

  async function loadRequests({ force = false } = {}) {
    if (state.authBlocked) return false;
    if (!force && state.inflight.requests) return state.inflight.requests;
    const seq = nextSeq("requests");

    const p = api("/api/admin/requests?limit=150&summary=1")
      .then((data) => {
        if (!isCurrentSeq("requests", seq)) return true;
        renderRequests(data);
        return true;
      })
      .catch((err) => {
        if (isCurrentSeq("requests", seq) && !err.isAuthError) {
          toast(`读取请求状态失败: ${err.message}`, "err");
        }
        return false;
      })
      .finally(() => {
        if (state.inflight.requests === p) delete state.inflight.requests;
      });
    state.inflight.requests = p;
    return p;
  }

  function renderRequests(data) {
    const cd = data.cooldown || {};
    const fq = data.free_quota || {};
    const w = data.worker || {};
    const active = data.active || [];
    const recent = data.recent || [];

    // Update Cooldown banner without tearing down DOM when mode/reason unchanged.
    const cdWrap = $("cooldown-card-wrap");
    if (cdWrap) {
      if (cd.active) {
        const reason = cd.reason || "豆包上游限流 / 滑块校验";
        const remainSec = String(Math.ceil(cd.remaining_s || 0));
        if (state.cooldownBannerMode === "active" && state.cooldownBannerReason === reason) {
          const secEl = $("cd-remaining-sec");
          if (secEl) secEl.textContent = remainSec;
        } else {
          state.cooldownBannerMode = "active";
          state.cooldownBannerReason = reason;
          cdWrap.innerHTML = `<div class="banner banner-warn">
            <div>
              <b>⚠️ 风控冷却保护已开启（剩余 <span id="cd-remaining-sec">${esc(remainSec)}</span> 秒）</b>
              <div style="font-size:12px;margin-top:2px;">触发原因：${esc(reason)}</div>
            </div>
            <button class="btn btn-sm" type="button" data-action="clear-cooldown">立即解除冷却</button>
          </div>`;
        }
      } else if (state.cooldownBannerMode !== "ok") {
        state.cooldownBannerMode = "ok";
        state.cooldownBannerReason = "";
        cdWrap.innerHTML = `<div class="banner banner-ok">
          <span>✓ 当前无风控冷却限制，接口正常放行所有请求</span>
        </div>`;
      }
    }

    // Update Free Quota banner only when its state changes.
    const qWrap = $("quota-card-wrap");
    if (qWrap) {
      const action =
        (state.overview && state.overview.config && state.overview.config.free_quota_exhausted_action) ||
        "fail_fast";
      const quotaSig = fq.exhausted ? `exhausted|${fq.date || ""}|${action}|${fq.reason || ""}` : "ok";
      if (quotaSig !== state.quotaBannerSig) {
        state.quotaBannerSig = quotaSig;
        if (fq.exhausted) {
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
            <button class="btn btn-sm" type="button" data-action="clear-free-quota">清除耗尽标记</button>
          </div>`;
        } else {
          qWrap.innerHTML = "";
        }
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

    const prevCache = state.recentById;
    state.recentById = {};
    recent.forEach((r) => {
      const prev = prevCache[r.id];
      if (prev && r.prompt_full === undefined && prev.prompt_full !== undefined) {
        state.recentById[r.id] = { ...r, prompt_full: prev.prompt_full, error_full: prev.error_full };
      } else {
        state.recentById[r.id] = r;
      }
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
          return `<tr class="clickable-row" data-action="open-req-detail" data-req-id="${esc(r.id)}">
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

  function renderReqDetailContent(r, loading = false, loadErr = "") {
    state.detailPromptText = r.prompt_full ?? r.prompt_preview ?? "";
    $("req-detail-title").textContent = `请求详情 #${r.id}`;
    const metaItems = [
      `模型：${r.model || "-"}（${r.kind || "-"}）`,
      `比例：${r.ratio || "auto"}`,
      `通道：${r.transport || "-"}`,
      `状态：${r.status} (HTTP ${r.http_status})`,
      `耗时：${r.duration_s}s`,
      `时间：${r.started_time || "-"} → ${r.finished_time || "-"}`,
    ];
    const errFull = r.error_full ?? r.error ?? "";
    const statusNote = loading
      ? `<div class="muted" style="font-size:12px;">正在加载完整提示词与报错详情…</div>`
      : loadErr
        ? `<div class="muted" style="font-size:12px;">完整详情不可用（${esc(loadErr)}），当前展示摘要内容</div>`
        : "";
    $("req-detail-body").innerHTML = `
      <div class="meta-chips mono">${metaItems.map((m) => `<span class="meta-chip">${esc(m)}</span>`).join("")}</div>
      ${statusNote}
      <div>
        <div style="font-size:12.5px;font-weight:600;margin-bottom:5px;">原始提示词</div>
        <pre class="detail-pre">${esc(state.detailPromptText || "(空)")}</pre>
      </div>
      ${errFull ? `<div>
        <div style="font-size:12.5px;font-weight:600;color:var(--danger);margin-bottom:5px;">错误信息</div>
        <pre class="detail-pre" style="border-color:var(--danger-border);">${esc(errFull)}</pre>
      </div>` : ""}
    `;
  }

  async function openReqDetail(reqId) {
    const sel = window.getSelection ? window.getSelection().toString() : "";
    if (sel) return;
    const r = state.recentById[reqId];
    if (!r) return;

    const seq = nextSeq("reqDetail");
    const hasFullPrompt = r.prompt_full !== undefined;
    const hasFullError = !r.error || r.error_full !== undefined;

    if (hasFullPrompt && hasFullError) {
      renderReqDetailContent(r, false);
      openModal("modal-req-detail", "btn-req-detail-ok");
      return;
    }

    renderReqDetailContent(r, true);
    openModal("modal-req-detail", "btn-req-detail-ok");

    try {
      const detail = await api(`/api/admin/requests/${encodeURIComponent(reqId)}`);
      if (!isCurrentSeq("reqDetail", seq)) return;
      const merged = { ...r, ...(detail && detail.request ? detail.request : detail) };
      state.recentById[reqId] = merged;
      if ($("modal-req-detail").classList.contains("open")) {
        renderReqDetailContent(merged, false);
      }
    } catch (err) {
      if (!isCurrentSeq("reqDetail", seq)) return;
      if ($("modal-req-detail").classList.contains("open")) {
        renderReqDetailContent(r, false, err.message);
      }
    }
  }

  // ---------------- 6. 用量 ----------------

  async function loadUsage({ force = false } = {}) {
    if (state.authBlocked) return false;
    if (!force && state.inflight.usage) return state.inflight.usage;
    const seq = nextSeq("usage");

    const p = api("/api/admin/usage?days=14")
      .then((data) => {
        if (!isCurrentSeq("usage", seq)) return true;
        renderUsage(data);
        return true;
      })
      .catch((err) => {
        if (isCurrentSeq("usage", seq) && !err.isAuthError) {
          toast(`加载用量统计失败: ${err.message}`, "err");
        }
        return false;
      })
      .finally(() => {
        if (state.inflight.usage === p) delete state.inflight.usage;
      });
    state.inflight.usage = p;
    return p;
  }

  function computeStackedBarHeights(hTotal, counts) {
    const heights = [0, 0, 0, 0];
    const total = counts.reduce((sum, n) => sum + n, 0);
    if (hTotal <= 0 || total <= 0) return heights;

    let lastPositiveIdx = -1;
    for (let i = 0; i < counts.length; i++) {
      if (counts[i] > 0) lastPositiveIdx = i;
    }
    let used = 0;
    for (let i = 0; i < counts.length; i++) {
      if (counts[i] <= 0) continue;
      if (i === lastPositiveIdx) {
        heights[i] = Math.max(0, hTotal - used);
      } else {
        const h = Math.min(hTotal - used, Math.round((counts[i] / total) * hTotal));
        heights[i] = h;
        used += h;
      }
    }
    return heights;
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

    // Stacked bar chart unified by request counts (fallback to image counts for legacy days)
    const series = u.daily_series || [];
    const maxVal = Math.max(1, ...series.map((d) => d.requests || 0));
    $("usage-chart").innerHTML = series
      .map((d) => {
        const reqs = d.requests || 0;
        const hTotal = reqs > 0 ? Math.max(4, Math.round((reqs / maxVal) * 120)) : 0;
        const hasReqBreakdown =
          (typeof d.free_req === "number" || typeof d.work_req === "number") &&
          ((d.free_req || 0) + (d.work_req || 0) > 0 || ((d.free_images || 0) === 0 && (d.work_images || 0) === 0));
        const freeCount = hasReqBreakdown ? (d.free_req || 0) : (d.free_images || 0);
        const workCount = hasReqBreakdown ? (d.work_req || 0) : (d.work_images || 0);
        const chatCount = d.chat_turns || 0;
        const errCount = d.errors || 0;
        const [hFree, hWork, hChat, hErr] = computeStackedBarHeights(hTotal, [
          freeCount,
          workCount,
          chatCount,
          errCount,
        ]);
        const freeTip = hasReqBreakdown
          ? `免费生图: ${freeCount} 次 (${d.free_images || 0} 张)`
          : `免费生图: ${d.free_images || 0} 张`;
        const workTip = hasReqBreakdown
          ? `积分生图: ${workCount} 次 (${d.work_images || 0} 张)`
          : `积分生图: ${d.work_images || 0} 张`;
        const tip = `${d.date}\n总请求: ${reqs}\n${freeTip}\n${workTip}\n对话: ${chatCount}\n失败: ${errCount}`;
        return `<div class="chart-col" title="${esc(tip)}">
          <div class="chart-count">${reqs ? reqs : ""}</div>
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

  function setConfigDirty(dirty) {
    state.configDirty = Boolean(dirty);
    const badge = $("cfg-dirty-badge");
    if (badge) badge.style.display = state.configDirty ? "inline-flex" : "none";
  }

  function updateAdminPwdFieldState() {
    const wrap = $("cfg-current-admin-pwd-wrap");
    const newPwdVal = ($("cfg-admin-pwd") && $("cfg-admin-pwd").value.trim()) || "";
    const needOldPwd = Boolean(state.adminPasswordSet && (state.clearAdminPassword || newPwdVal));
    if (wrap) {
      wrap.style.display = needOldPwd ? "block" : "none";
      if (!needOldPwd && $("cfg-current-admin-pwd")) {
        $("cfg-current-admin-pwd").value = "";
      }
    }
  }

  function renderConfigRestartBanner(explicitFlags = null) {
    const banner = $("cfg-banner");
    if (!banner) return;
    const ov = state.overview || {};
    const needsApp = explicitFlags
      ? Boolean(explicitFlags.needs_app_restart || ov.pending_app_restart)
      : Boolean(ov.pending_app_restart);
    const needsWorker = explicitFlags
      ? Boolean(explicitFlags.needs_worker_restart || ov.pending_worker_restart)
      : Boolean(ov.pending_worker_restart);
    const sig = `${needsApp}|${needsWorker}`;
    if (sig === state.cfgBannerSig) return;
    state.cfgBannerSig = sig;
    if (needsApp) {
      banner.innerHTML = `<div class="banner banner-warn"><span>你修改了监听地址或端口，关闭并重新打开本软件后生效。</span></div>`;
    } else if (needsWorker) {
      banner.innerHTML = `<div class="banner banner-warn">
        <span>你修改了标签页并发数或浏览器窗口显示开关，重启内置浏览器后立即生效。</span>
        <button class="btn btn-sm btn-primary" type="button" data-action="restart-worker">立即重启浏览器</button>
      </div>`;
    } else {
      banner.innerHTML = "";
    }
  }

  async function loadConfigForm({ force = false, notifySuccess = false } = {}) {
    if (state.authBlocked) return false;
    if (!force && state.inflight.config) return state.inflight.config;
    const seq = nextSeq("config");

    const p = api("/api/admin/config")
      .then((res) => {
        if (!isCurrentSeq("config", seq)) return true;
        const c = res.config || {};
        const listen = res.listen || {};
        state.fullApiKey = c.api_key ?? "";
        state.fullApiKeyLoaded = true;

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
        $("cfg-apikey").type = "password";
        const toggleKeyBtn = $("btn-cfg-toggle-apikey");
        if (toggleKeyBtn) toggleKeyBtn.textContent = "显示";

        state.adminPasswordSet = Boolean(c.admin_password_set);
        state.clearAdminPassword = false;
        const pwdInput = $("cfg-admin-pwd");
        const curPwdInput = $("cfg-current-admin-pwd");
        const pwdBadge = $("cfg-admin-pwd-badge");
        const clearPwdBtn = $("btn-clear-admin-pwd");
        if (pwdInput) {
          pwdInput.value = "";
          pwdInput.placeholder = state.adminPasswordSet
            ? "已设置管理密码（留空表示保持不变）"
            : "留空则管理界面仅限本机访问";
        }
        if (curPwdInput) curPwdInput.value = "";
        if (pwdBadge) pwdBadge.style.display = state.adminPasswordSet ? "inline-flex" : "none";
        if (clearPwdBtn) {
          clearPwdBtn.style.display = state.adminPasswordSet ? "inline-flex" : "none";
          clearPwdBtn.textContent = "清除密码";
        }
        updateAdminPwdFieldState();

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
        setConfigDirty(false);
        renderConfigRestartBanner();
        if (notifySuccess) toast("已还原为已保存的配置", "ok");
        return true;
      })
      .catch((err) => {
        if (isCurrentSeq("config", seq) && !err.isAuthError) {
          toast(`读取配置失败: ${err.message}`, "err");
        }
        return false;
      })
      .finally(() => {
        if (state.inflight.config === p) delete state.inflight.config;
      });
    state.inflight.config = p;
    return p;
  }

  function parseConfigNumber(id, label, { integer = true, min, max } = {}) {
    const el = $(id);
    const raw = (el ? el.value : "").trim();
    if (raw === "") {
      if (el) el.focus();
      throw new Error(`${label}不能为空`);
    }
    const num = Number(raw);
    if (!Number.isFinite(num)) {
      if (el) el.focus();
      throw new Error(`${label}必须是有效数字`);
    }
    if (integer && !Number.isInteger(num)) {
      if (el) el.focus();
      throw new Error(`${label}必须是整数`);
    }
    if ((min !== undefined && num < min) || (max !== undefined && num > max)) {
      if (el) el.focus();
      throw new Error(`${label}需在 ${min} ~ ${max} 之间`);
    }
    return num;
  }

  async function saveConfigForm() {
    const hostEl = $("cfg-host");
    const host = (hostEl ? hostEl.value : "").trim();
    if (!host || /\s/.test(host)) {
      if (hostEl) hostEl.focus();
      toast("监听地址 (Host) 不能为空且不能包含空白字符", "warn");
      return;
    }

    let payload;
    try {
      payload = {
        host,
        port: parseConfigNumber("cfg-port", "监听端口", { integer: true, min: 1, max: 65535 }),
        api_key: $("cfg-apikey").value.trim(),
        pages: parseConfigNumber("cfg-pages", "并发标签页数量", { integer: true, min: 1, max: 6 }),
        transport: $("cfg-transport").value,
        headless: $("cfg-headless").checked,
        auto_restart: $("cfg-autorestart").checked,
        reuse_conversation: $("cfg-reuse-conv").checked,
        reuse_max_turns: parseConfigNumber("cfg-reuse-max-turns", "单对话自动轮换轮次", { integer: true, min: 0, max: 200 }),
        inject_single_image_guard: $("cfg-inject-guard").checked,
        retry_transient_errors: $("cfg-retry-transient").checked,
        keepalive_whitespace: $("cfg-keepalive-ws").checked,
        default_image_model: $("cfg-def-model").value,
        force_image_ratio: $("cfg-force-ratio").value,
        free_quota_exhausted_action: $("cfg-quota-action").value,
        default_reasoning_effort: $("cfg-effort").value,
        image_timeout: parseConfigNumber("cfg-img-timeout", "生图超时时间", { integer: true, min: 30, max: 900 }),
        chat_timeout: parseConfigNumber("cfg-chat-timeout", "对话超时时间", { integer: true, min: 30, max: 900 }),
        cooldown_seconds: parseConfigNumber("cfg-cooldown", "风控冷却秒数", { integer: true, min: 0, max: 3600 }),
        work_credit_per_image: parseConfigNumber("cfg-credit-unit", "单次积分估算值", { integer: false, min: 0, max: 10000 }),
      };
    } catch (valErr) {
      toast(valErr.message, "warn");
      return;
    }

    const newAdminPwd = $("cfg-admin-pwd").value.trim();
    const curAdminPwd = ($("cfg-current-admin-pwd") && $("cfg-current-admin-pwd").value.trim()) || "";

    if (state.clearAdminPassword) {
      if (state.authStatus && !state.authStatus.local) {
        const ok = confirm("当前正通过非本机地址访问，清除管理密码后远程管理入口将被立即锁定（仅允许本机 127.0.0.1 访问）。确定继续吗？");
        if (!ok) return;
      }
      payload.clear_admin_password = true;
      if (curAdminPwd) payload.current_admin_password = curAdminPwd;
    } else if (newAdminPwd) {
      payload.admin_password = newAdminPwd;
      if (state.adminPasswordSet && curAdminPwd) {
        payload.current_admin_password = curAdminPwd;
      }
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
      state.fullApiKey = payload.api_key;
      state.fullApiKeyLoaded = true;
      setConfigDirty(false);
      toast("配置已保存到 config.json", "ok");
      await loadConfigForm({ force: true });
      state.cfgBannerSig = "";
      renderConfigRestartBanner(res);
      pollOverview({ force: true });
    } catch (err) {
      if (!err.isAuthError) toast(`保存失败: ${err.message}`, "err");
    }
  }

  // ---------------- 8. API 试用 ----------------

  async function buildInferenceAuthHeaders() {
    const headers = { "Content-Type": "application/json" };
    const key = hasConfiguredApiKey() ? await ensureFullApiKey(true) : "";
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

    revokeGalleryObjectUrls();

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
      const headers = await buildInferenceAuthHeaders();
      const body = { model, prompt, size, n, response_format: "b64_json" };
      if (model === "work") body.reasoning_effort = effort;

      const resp = await fetch("/v1/images/generations", {
        method: "POST",
        headers,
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
      const imgs = Array.isArray(data.data) ? data.data : [];
      const actualRatio = data.ratio || size;
      timerEl.textContent = `生成完成 · 共 ${imgs.length} 张 · 耗时 ${elapsed}s · 后端 ${data.backend || model} (${actualRatio})`;

      const tsStamp = Date.now();
      const cardsHtml = imgs
        .map((item, idx) => {
          let src = "";
          let ext = "png";
          if (item && item.b64_json) {
            const mime = sanitizeImageMime(item.mime_type);
            if (!mime) {
              return `<div class="img-card"><div class="muted" style="padding:24px;text-align:center;">#${idx + 1} 不支持的图片类型，已拦截</div></div>`;
            }
            ext = mimeToExt(mime);
            try {
              const blob = b64ToBlob(item.b64_json, mime);
              src = URL.createObjectURL(blob);
              state.galleryObjectUrls.push(src);
            } catch {
              return `<div class="img-card"><div class="muted" style="padding:24px;text-align:center;">#${idx + 1} 图片数据解码失败</div></div>`;
            }
          } else if (item && item.url) {
            const safeUrl = normalizeSafeHttpUrl(item.url);
            if (!safeUrl) {
              return `<div class="img-card"><div class="muted" style="padding:24px;text-align:center;">#${idx + 1} 图片地址不安全，已拦截</div></div>`;
            }
            const mime = sanitizeImageMime(item.mime_type);
            ext = mime ? mimeToExt(mime) : "png";
            src = safeUrl;
          } else {
            return `<div class="img-card"><div class="muted" style="padding:24px;text-align:center;">#${idx + 1} 缺少图片内容</div></div>`;
          }

          const filename = `doubao_${tsStamp}_${idx + 1}.${ext}`;
          return `<div class="img-card">
            <img src="${esc(src)}" alt="generated-${idx}" data-action="lightbox" data-filename="${esc(filename)}" />
            <div class="img-card-bar">
              <span>#${idx + 1} · ${esc(data.backend || model)} (${esc(actualRatio)})</span>
              <a class="btn btn-sm" href="${esc(src)}" download="${esc(filename)}">保存图片</a>
            </div>
          </div>`;
        })
        .join("");

      box.innerHTML = `<div class="img-gallery">${cardsHtml}</div>`;
      pollOverview({ force: true });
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

  function renderFinalChatBubble(bubble, text, errorNote = "") {
    const content = String(text || "");
    if (!content && !errorNote) {
      bubble.classList.remove("md-body");
      bubble.textContent = "(空回复)";
      return;
    }
    bubble.classList.add("md-body");
    const mdHtml = content ? renderMarkdownSafe(content) : "";
    const errHtml = errorNote
      ? `<p style="color:var(--danger);margin-top:8px;">${esc(errorNote)}</p>`
      : "";
    bubble.innerHTML = mdHtml + errHtml;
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
    let rafId = null;
    const scheduleStreamPaint = () => {
      if (rafId !== null) return;
      rafId = requestAnimationFrame(() => {
        rafId = null;
        botBubble.textContent = reply;
        chatBox.scrollTop = chatBox.scrollHeight;
      });
    };
    const cancelStreamPaint = () => {
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
    };

    const consumeSseBlock = (block) => {
      for (const line of block.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const raw = line.slice(5).trim();
        if (!raw || raw === "[DONE]") continue;
        const parsed = JSON.parse(raw);
        if (parsed.error) throw new Error(parsed.error.message || "对话服务返回错误");
        const piece = parsed.choices?.[0]?.delta?.content || "";
        if (piece) {
          reply += piece;
          scheduleStreamPaint();
        }
      }
    };

    try {
      const headers = await buildInferenceAuthHeaders();
      const resp = await fetch("/v1/chat/completions", {
        method: "POST",
        headers,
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

      cancelStreamPaint();
      if (!reply.trim()) {
        renderFinalChatBubble(botBubble, "");
        state.chatHistory.pop();
      } else {
        renderFinalChatBubble(botBubble, reply);
        state.chatHistory.push({ role: "assistant", content: reply });
      }
      chatBox.scrollTop = chatBox.scrollHeight;
    } catch (err) {
      cancelStreamPaint();
      if (err && err.name === "AbortError") {
        if (reply.trim()) {
          renderFinalChatBubble(botBubble, reply, "[已停止生成]");
          state.chatHistory.push({ role: "assistant", content: reply });
        } else {
          botBubble.classList.remove("md-body");
          botBubble.textContent = "[已停止生成]";
          state.chatHistory.pop();
        }
      } else {
        if (reply.trim()) {
          renderFinalChatBubble(botBubble, reply, `[请求中断] ${err.message}`);
        } else {
          botBubble.classList.remove("md-body");
          botBubble.textContent = `[请求出错] ${err.message}`;
        }
        state.chatHistory.pop();
      }
      chatBox.scrollTop = chatBox.scrollHeight;
    } finally {
      cancelStreamPaint();
      state.chatting = false;
      state.chatAbort = null;
      $("btn-pg-chat-send").disabled = false;
      if (cancelChatBtn) cancelChatBtn.style.display = "none";
    }
  }

  // ---------------- 9. 版本与更新 & 安全 Markdown 渲染 ----------------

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

  function formatEmphasis(escapedText) {
    let out = escapedText;
    out = out.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
    return out;
  }

  function renderInlineMd(rawText) {
    // Strip NUL so NUL-delimited placeholders can never collide with untrusted input.
    let src = String(rawText ?? "").replace(/\u0000/g, "");
    const tokens = [];
    const stash = (html, raw) => {
      const idx = tokens.length;
      tokens.push({ html, raw });
      return `\u0000T${idx}\u0000`;
    };
    const resolveRaw = (str) =>
      String(str ?? "").replace(/\u0000T(\d+)\u0000/g, (_, idx) => tokens[Number(idx)]?.raw ?? "");

    // 1. Inline code spans
    src = src.replace(/`([^`\n]+)`/g, (full, code) => stash(`<code>${esc(code)}</code>`, full));

    // 2. Markdown images ![alt](url) — extracted into isolated placeholders so link/emphasis
    //    passes can never see or cross into generated HTML attributes.
    src = src.replace(/!\[([^\]\n]*)\]\(([^)\s]+)\)/g, (full, alt, rawUrl) => {
      const plainAlt = resolveRaw(alt);
      const plainUrl = resolveRaw(rawUrl);
      const safeUrl = normalizeSafeHttpUrl(plainUrl);
      if (!safeUrl) return stash(esc(plainAlt), full);
      return stash(
        `<img src="${esc(safeUrl)}" alt="${esc(plainAlt)}" data-action="lightbox" data-filename="doubao_chat.png" />`,
        full
      );
    });

    // 3. Markdown links [label](url)
    src = src.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (full, label, rawUrl) => {
      const plainUrl = resolveRaw(rawUrl);
      const safeUrl = normalizeSafeHttpUrl(plainUrl);
      const safeLabel = formatEmphasis(esc(label));
      if (!safeUrl) return stash(safeLabel, full);
      return stash(
        `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${safeLabel}</a>`,
        full
      );
    });

    // 4. Escape remaining plain text and apply bold/italic only to escaped plain text.
    let out = formatEmphasis(esc(src));

    // 5. Restore stashed HTML tokens (max 2 passes for code/img nested inside link labels).
    for (let pass = 0; pass < 2 && out.includes("\u0000T"); pass++) {
      out = out.replace(/\u0000T(\d+)\u0000/g, (_, idx) => tokens[Number(idx)]?.html ?? "");
    }
    return out;
  }

  function renderMarkdownSafe(md) {
    const text = String(md || "").replace(/\r\n?/g, "\n").trim();
    if (!text) return "";

    const lines = text.split("\n");
    const html = [];
    let i = 0;

    const isTableSep = (line) => /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
    const splitTableRow = (line) =>
      line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());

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

    const curVer = (data && data.current_version) || state.meta.version || "0.2.1";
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

    const fallbackReleaseUrl = `${state.meta.repo_url}/releases`;
    const releaseUrl = normalizeSafeHttpUrl(data.release_url) || fallbackReleaseUrl;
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
          (a) =>
            a &&
            typeof a.name === "string" &&
            a.name.toLowerCase().endsWith(".zip") &&
            isSafeHttpUrl(a.download_url)
        );
        if (zipAsset) {
          zipLink.href = normalizeSafeHttpUrl(zipAsset.download_url);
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
        notesBox.innerHTML =
          rendered || `<div class="muted">该发行版本未提供更新说明，可点击「在 GitHub 查看」。</div>`;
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
    if (state.authBlocked || state.checkingUpdate) return;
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
      if (err && err.isAuthError) return;
      const fallback = {
        ok: false,
        current_version: state.meta.version || "0.2.1",
        latest_version: "",
        has_update: false,
        release_url: `${state.meta.repo_url}/releases`,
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

  async function loadVersion({ force = false } = {}) {
    if (state.authBlocked) return;
    if (state.updateInfo) {
      renderUpdateState(state.updateInfo);
    } else {
      checkUpdates(false, true);
    }
    if (!force && state.inflight.version) return state.inflight.version;
    const seq = nextSeq("version");

    const p = api("/api/admin/version")
      .then((v) => {
        if (!isCurrentSeq("version", seq)) return;
        applyServerMeta({ version: v.version, meta: { version: v.version, repo_url: v.repo_url } });
        $("version-info-box").innerHTML = `
          <table class="table">
            <tbody>
              <tr><td style="width:180px;" class="muted">软件版本</td><td class="mono"><b>Doubao2API v${esc(v.version)}</b></td></tr>
              <tr><td class="muted">监听地址</td><td class="mono">${esc(v.listen && v.listen.base_url)}</td></tr>
              <tr><td class="muted">Python 运行环境</td><td class="mono">Python ${esc(v.python)} (${esc(v.platform)})</td></tr>
              <tr><td class="muted">工作目录</td><td class="mono">${esc(v.workspace)}</td></tr>
              <tr><td class="muted">内置 Camoufox 浏览器</td><td>${v.camoufox_present ? '<span class="badge badge-ok">已就绪</span>' : '<span class="badge badge-err">未找到</span>'} <span class="mono muted" style="font-size:12px;">${esc(v.camoufox_path)}</span></td></tr>
              <tr><td class="muted">配置文件路径</td><td class="mono">${esc(v.config_path)}</td></tr>
              <tr><td class="muted">登录态缓存文件</td><td class="mono">${esc(v.session_path)}</td></tr>
              <tr><td class="muted">日志与统计目录</td><td class="mono">${esc(v.log_dir)}  |  ${esc(v.data_dir)}</td></tr>
            </tbody>
          </table>`;
      })
      .catch((err) => {
        if (isCurrentSeq("version", seq) && !err.isAuthError) {
          $("version-info-box").textContent = `读取失败: ${err.message}`;
        }
      })
      .finally(() => {
        if (state.inflight.version === p) delete state.inflight.version;
      });
    state.inflight.version = p;
    return p;
  }

  // ---------------- Action Handlers (Delegated, No Inline Handlers) ----------------

  async function extractSession(triggerBtn = null) {
    $("acc-dropdown").classList.remove("open");
    await withBusy(triggerBtn, async () => {
      toast("正在从豆包桌面客户端提取 Cookie（可能需 10~60 秒）…", "warn");
      try {
        await api("/api/admin/account/refresh", {
          method: "POST",
          body: JSON.stringify({ restart_worker: true }),
          timeoutMs: 210000,
        });
        toast("提取成功，正在重启内置浏览器加载新登录态", "ok");
        await pollOverview({ force: true });
        await loadAccount(true, { force: true });
      } catch (err) {
        if (!err.isAuthError) toast(`提取失败: ${err.message}`, "err");
      }
    });
  }

  function openImport() {
    $("acc-dropdown").classList.remove("open");
    openModal("modal-import", "import-cookie-text");
  }

  function closeImport() {
    const ta = $("import-cookie-text");
    if (ta) ta.value = "";
    closeModal("modal-import");
  }

  async function restartWorker(triggerBtn = null) {
    await withBusy(triggerBtn, async () => {
      try {
        await api("/api/admin/worker/restart", { method: "POST" });
        toast("正在重启内置浏览器…", "ok");
        if (state.overview) {
          state.overview.pending_worker_restart = false;
        }
        state.cfgBannerSig = "";
        renderConfigRestartBanner();
        setTimeout(() => pollOverview({ force: true }), 400);
      } catch (err) {
        if (!err.isAuthError) toast(`重启失败: ${err.message}`, "err");
      }
    });
  }

  async function toggleModel(modelId, enabled, checkboxEl = null) {
    if (!modelId || state.togglingModels.has(modelId)) return;
    const modelObj = state.models.find((m) => m.id === modelId);
    if (!enabled && modelObj && modelObj.is_default) {
      if (checkboxEl) checkboxEl.checked = true;
      toast("当前默认生图模型不可直接停用，请先将其他模型设为默认", "warn");
      return;
    }

    state.togglingModels.add(modelId);
    if (checkboxEl) checkboxEl.disabled = true;
    try {
      const res = await api("/api/admin/models/toggle", {
        method: "POST",
        body: JSON.stringify({ model_id: modelId, enabled }),
      });
      state.models = res.models || [];
      if (res.default_image_model) state.defaultImageModel = res.default_image_model;
      if (state.overview && state.overview.config) {
        state.overview.config.disabled_models = state.models
          .filter((m) => !m.enabled)
          .map((m) => m.id);
      }
      toast(`模型 ${modelId} 已${enabled ? "启用" : "停用"}`, "ok");
      renderModels();
      syncModelDropdowns();
      if (state.activeTab === "access") renderAccess();
      pollOverview({ force: true });
    } catch (err) {
      if (!err.isAuthError) toast(`操作失败: ${err.message}`, "err");
      await loadModels({ force: true });
    } finally {
      state.togglingModels.delete(modelId);
      renderModels();
    }
  }

  async function setDefaultModel(modelId, triggerBtn = null) {
    if (!modelId) return;
    await withBusy(triggerBtn, async () => {
      try {
        const res = await api("/api/admin/models/default", {
          method: "POST",
          body: JSON.stringify({ model_id: modelId }),
        });
        state.models = res.models || [];
        state.defaultImageModel = res.default_image_model || modelId;
        if (state.overview && state.overview.config) {
          state.overview.config.default_image_model = state.defaultImageModel;
          state.overview.config.disabled_models = state.models
            .filter((m) => !m.enabled)
            .map((m) => m.id);
        }
        toast(`已将 ${modelId} 设为默认生图模型`, "ok");
        renderModels();
        syncModelDropdowns();
        pollOverview({ force: true });
      } catch (err) {
        if (!err.isAuthError) toast(`设置失败: ${err.message}`, "err");
      }
    });
  }

  async function clearCooldown(triggerBtn = null) {
    await withBusy(triggerBtn, async () => {
      try {
        await api("/api/admin/cooldown/clear", { method: "POST" });
        toast("已解除风控冷却", "ok");
        state.lastRequestsSig = "";
        state.cooldownBannerMode = "";
        await loadRequests({ force: true });
        pollOverview({ force: true });
      } catch (err) {
        if (!err.isAuthError) toast(`解除冷却失败: ${err.message}`, "err");
      }
    });
  }

  async function clearFreeQuota(triggerBtn = null) {
    await withBusy(triggerBtn, async () => {
      try {
        await api("/api/admin/quota/clear", { method: "POST" });
        toast("已清除今日免费额度耗尽标记", "ok");
        state.lastRequestsSig = "";
        state.quotaBannerSig = "";
        await loadRequests({ force: true });
        pollOverview({ force: true });
      } catch (err) {
        if (!err.isAuthError) toast(`清除标记失败: ${err.message}`, "err");
      }
    });
  }

  // ---------------- Polling Lifecycle ----------------

  function stopPolling() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function scheduleNextPoll() {
    stopPolling();
    if (document.hidden || state.authBlocked) return;
    state.pollTimer = setTimeout(runPollTick, 2400);
  }

  async function runPollTick() {
    state.pollTimer = null;
    if (document.hidden || state.authBlocked) return;

    if (!state.authStatus) {
      await bootstrapAuthAndStart();
      return;
    }

    const tasks = [pollOverview()];
    if (state.activeTab === "logs" && !state.logStream) {
      tasks.push(pollLogs(true));
    } else if (state.activeTab === "requests") {
      tasks.push(loadRequests());
    } else if (state.activeTab === "account") {
      tasks.push(loadAccount(false));
    }
    await Promise.allSettled(tasks);
    scheduleNextPoll();
  }

  async function bootstrapAuthAndStart() {
    try {
      const authStatus = await api("/api/admin/auth/status", { suppressAuthModal: true });
      state.authStatus = authStatus;
      if (authStatus.auth_required && !state.adminToken) {
        enterAuthRequiredState(authStatus);
        return false;
      }
      state.authBlocked = false;
      const ovRes = await pollOverview({ force: true });
      if (ovRes === "auth_error") {
        state.adminToken = "";
        sessionStorage.removeItem("db2api_admin_token");
        return false;
      }
      if (state.activeTab !== "account" && state.activeTab !== "models") {
        loadModels({ force: true });
      }
      switchTab(state.activeTab);
      checkUpdates(false, true);
      scheduleNextPoll();
      return true;
    } catch (err) {
      if (err && err.isAuthError) {
        enterAuthRequiredState(state.authStatus, err.message);
        return false;
      }
      setSidebarStatus("连接断开", "status-text error", "无法连接本地服务");
      scheduleNextPoll();
      return false;
    }
  }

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

    const btnMobileMenu = $("btn-mobile-menu");
    if (btnMobileMenu) {
      btnMobileMenu.addEventListener("click", () => {
        const isOpen = $("app-sidebar").classList.contains("open");
        setMobileSidebarOpen(!isOpen);
      });
    }
    const sidebarBackdrop = $("sidebar-backdrop");
    if (sidebarBackdrop) {
      sidebarBackdrop.addEventListener("click", () => setMobileSidebarOpen(false));
    }

    document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.goto));
    });

    $("btn-worker-toggle").addEventListener("click", (e) => {
      const btn = e.currentTarget;
      const action = btn.dataset.action || "stop";
      withBusy(btn, async () => {
        try {
          await api(`/api/admin/worker/${action}`, { method: "POST" });
          toast(action === "stop" ? "正在停止工作服务…" : "正在启动工作服务…", "ok");
          setTimeout(() => pollOverview({ force: true }), 350);
        } catch (err) {
          if (!err.isAuthError) toast(`操作失败: ${err.message}`, "err");
        }
      });
    });

    $("btn-worker-restart").addEventListener("click", (e) => restartWorker(e.currentTarget));

    // Logs
    $("btn-logs-clear").addEventListener("click", (e) => {
      withBusy(
        e.currentTarget,
        async () => {
          const preClearSeq = state.lastLogSeq;
          try {
            const res = await api("/api/admin/logs/clear", { method: "POST" });
            if (typeof res.latest_seq === "number") {
              if (res.latest_seq < preClearSeq) {
                state.allLogs = [];
                state.lastLogSeq = res.latest_seq;
                disconnectLogStream(true);
                renderLogs();
                connectLogStream();
              } else {
                state.allLogs = state.allLogs.filter((entry) => entry.seq > res.latest_seq);
                state.lastLogSeq = Math.max(state.lastLogSeq, res.latest_seq);
                renderLogs();
              }
            } else {
              state.allLogs = [];
              renderLogs();
              await pollLogs(false, { connectAfter: true, force: true });
            }
            toast("已清空内存日志", "ok");
          } catch (err) {
            if (!err.isAuthError) toast(`清空日志失败: ${err.message}`, "err");
          }
        },
        "清空中…"
      );
    });
    ["log-search", "log-level", "log-source"].forEach((id) =>
      $(id).addEventListener("input", renderLogs)
    );

    // Account
    $("btn-acc-refresh-state").addEventListener("click", (e) => {
      withBusy(
        e.currentTarget,
        async () => {
          const results = await Promise.allSettled([
            pollOverview({ force: true }),
            loadAccount(true, { force: true }),
          ]);
          const allOk = results.every((r) => r.status === "fulfilled" && r.value === true);
          if (allOk) {
            toast("状态已刷新", "ok");
          } else if (!state.authBlocked) {
            toast("部分状态刷新失败，请稍后重试", "warn");
          }
        },
        "刷新中…"
      );
    });
    $("btn-acc-menu-trigger").addEventListener("click", (e) => {
      e.stopPropagation();
      $("acc-dropdown").classList.toggle("open");
    });
    document.addEventListener("click", () => $("acc-dropdown").classList.remove("open"));
    $("btn-acc-extract").addEventListener("click", (e) => extractSession(e.currentTarget));
    $("btn-acc-import-open").addEventListener("click", openImport);
    ["acc-filter", "acc-status-filter"].forEach((id) =>
      $(id).addEventListener("input", () => {
        if (state.accountData) renderAccount(state.accountData, true);
      })
    );

    // Account table delegated actions
    $("acc-table-body").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-action]");
      if (!btn) return;
      const action = btn.dataset.action;
      if (action === "extract-session") extractSession(btn);
      else if (action === "open-import") openImport();
      else if (action === "restart-worker") restartWorker(btn);
    });

    // Import Modal
    $("btn-import-close").addEventListener("click", closeImport);
    $("btn-import-cancel").addEventListener("click", closeImport);
    $("modal-import").addEventListener("click", (e) => {
      if (e.target === $("modal-import")) closeImport();
    });
    $("btn-import-submit").addEventListener("click", (e) => {
      withBusy(
        e.currentTarget,
        async () => {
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
            closeImport();
            toast("Cookie 导入成功，正在重启浏览器", "ok");
            await pollOverview({ force: true });
            loadAccount(true, { force: true });
          } catch (err) {
            if (!err.isAuthError) toast(err.message, "err");
          }
        },
        "导入中…"
      );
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
      btnToggleMask.addEventListener("click", (e) => {
        withBusy(e.currentTarget, async () => {
          if (!state.revealApiKey && hasConfiguredApiKey() && !state.fullApiKey) {
            await ensureFullApiKey(false);
          }
          state.revealApiKey = !state.revealApiKey;
          renderAccess();
        });
      });
    }
    const btnCopyKey = $("btn-copy-key");
    if (btnCopyKey) {
      btnCopyKey.addEventListener("click", (e) => {
        withBusy(e.currentTarget, async () => {
          const key = await ensureFullApiKey(false);
          if (key) {
            copyText(key, "API Key 已复制");
          } else {
            toast("未能获取完整 API Key", "warn");
          }
        });
      });
    }
    $("btn-copy-snippet").addEventListener("click", (e) => {
      withBusy(e.currentTarget, async () => {
        const ov = state.overview;
        if (!ov) {
          copyText($("snippet-box").textContent, "示例代码已复制");
          return;
        }
        if (hasConfiguredApiKey()) {
          const realKey = await ensureFullApiKey(true);
          if (realKey) {
            const snippets = buildAccessSnippets(ov, realKey);
            const code = snippets[state.activeSnippet] || snippets.client;
            copyText(code, "示例代码已复制（含完整 API Key）");
          } else {
            await copyText(
              $("snippet-box").textContent,
              "未能获取完整密钥，已复制含掩码 **** 的示例（粘贴前请替换为真实 API Key）",
              "warn"
            );
          }
        } else {
          copyText($("snippet-box").textContent, "示例代码已复制");
        }
      });
    });
    document.querySelectorAll("#snippet-tabs .sub-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        document.querySelectorAll("#snippet-tabs .sub-tab").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        state.activeSnippet = tab.dataset.snip;
        renderAccess();
      });
    });

    // Models
    $("btn-models-refresh").addEventListener("click", (e) =>
      withBusy(e.currentTarget, () => loadModels({ force: true }))
    );
    ["models-search", "models-kind"].forEach((id) =>
      $(id).addEventListener("input", renderModels)
    );
    $("models-tbody").addEventListener("click", (e) => {
      const btn = e.target.closest('[data-action="set-default-model"]');
      if (!btn) return;
      setDefaultModel(btn.dataset.modelId, btn);
    });
    $("models-tbody").addEventListener("change", (e) => {
      const input = e.target.closest('input[data-action="toggle-model"]');
      if (!input) return;
      toggleModel(input.dataset.modelId, input.checked, input);
    });

    // Requests
    $("btn-req-refresh").addEventListener("click", (e) =>
      withBusy(e.currentTarget, () => loadRequests({ force: true }))
    );
    $("btn-req-clear-history").addEventListener("click", (e) => {
      withBusy(
        e.currentTarget,
        async () => {
          try {
            await api("/api/admin/requests/clear", { method: "POST" });
            toast("历史请求记录已清空", "ok");
            state.lastRequestsSig = "";
            await loadRequests({ force: true });
          } catch (err) {
            if (!err.isAuthError) toast(`清空记录失败: ${err.message}`, "err");
          }
        },
        "清空中…"
      );
    });
    $("cooldown-card-wrap").addEventListener("click", (e) => {
      const btn = e.target.closest('[data-action="clear-cooldown"]');
      if (btn) clearCooldown(btn);
    });
    $("quota-card-wrap").addEventListener("click", (e) => {
      const btn = e.target.closest('[data-action="clear-free-quota"]');
      if (btn) clearFreeQuota(btn);
    });
    $("recent-req-tbody").addEventListener("click", (e) => {
      const row = e.target.closest('tr[data-action="open-req-detail"]');
      if (row && row.dataset.reqId) {
        openReqDetail(row.dataset.reqId);
      }
    });

    // Usage
    $("btn-usage-refresh").addEventListener("click", (e) =>
      withBusy(e.currentTarget, () => loadUsage({ force: true }))
    );
    $("btn-usage-reset").addEventListener("click", (e) => {
      if (!confirm("确定要清空所有历史用量统计吗？")) return;
      withBusy(
        e.currentTarget,
        async () => {
          try {
            const res = await api("/api/admin/usage/reset", { method: "POST" });
            renderUsage(res);
            toast("用量统计已重置", "ok");
          } catch (err) {
            if (!err.isAuthError) toast(`重置失败: ${err.message}`, "err");
          }
        },
        "重置中…"
      );
    });

    // Config
    $("view-config").addEventListener("input", (e) => {
      if (e.target.matches("input, select, textarea")) {
        setConfigDirty(true);
      }
    });
    $("view-config").addEventListener("change", (e) => {
      if (e.target.matches("input, select, textarea")) {
        setConfigDirty(true);
      }
    });
    $("cfg-banner").addEventListener("click", (e) => {
      const btn = e.target.closest('[data-action="restart-worker"]');
      if (btn) restartWorker(btn);
    });
    $("btn-cfg-reload").addEventListener("click", (e) => {
      if (state.configDirty && !confirm("当前有未保存的修改，确定还原为已保存的配置吗？")) {
        return;
      }
      withBusy(e.currentTarget, () => loadConfigForm({ force: true, notifySuccess: true }), "还原中…");
    });
    $("btn-cfg-save").addEventListener("click", (e) =>
      withBusy(e.currentTarget, saveConfigForm, "保存中…")
    );
    const btnCfgToggleApiKey = $("btn-cfg-toggle-apikey");
    if (btnCfgToggleApiKey) {
      btnCfgToggleApiKey.addEventListener("click", () => {
        const keyInput = $("cfg-apikey");
        if (!keyInput) return;
        const showing = keyInput.type === "text";
        keyInput.type = showing ? "password" : "text";
        btnCfgToggleApiKey.textContent = showing ? "显示" : "隐藏";
      });
    }
    const btnClearPwd = $("btn-clear-admin-pwd");
    if (btnClearPwd) {
      btnClearPwd.addEventListener("click", () => {
        state.clearAdminPassword = !state.clearAdminPassword;
        $("cfg-admin-pwd").value = "";
        btnClearPwd.textContent = state.clearAdminPassword ? "取消清除" : "清除密码";
        setConfigDirty(true);
        updateAdminPwdFieldState();
        toast(
          state.clearAdminPassword ? "点击“保存配置”后将清除管理密码" : "已取消清除管理密码",
          "warn"
        );
      });
    }
    $("cfg-admin-pwd").addEventListener("input", () => {
      if ($("cfg-admin-pwd").value.trim()) {
        state.clearAdminPassword = false;
        if (btnClearPwd) btnClearPwd.textContent = "清除密码";
      }
      updateAdminPwdFieldState();
    });
    $("btn-gen-key").addEventListener("click", () => {
      const rand = Array.from(crypto.getRandomValues(new Uint8Array(16)))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
      $("cfg-apikey").value = `sk-db-${rand}`;
      setConfigDirty(true);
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

    $("pg-ratio-override-banner").addEventListener("click", (e) => {
      const btn = e.target.closest('[data-action="goto-tab"]');
      if (btn && btn.dataset.tab) switchTab(btn.dataset.tab);
    });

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

    // Delegated Lightbox clicks for gallery, chat markdown, and release notes
    ["pg-img-result", "pg-chat-box", "ver-release-notes"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener("click", (e) => {
        const img = e.target.closest('img[data-action="lightbox"]');
        if (!img || img.closest("a")) return;
        openLightbox(img.src, img.dataset.filename || "doubao.png");
      });
    });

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
    const closeReqDetail = () => {
      nextSeq("reqDetail");
      closeModal("modal-req-detail");
    };
    $("btn-req-detail-close").addEventListener("click", closeReqDetail);
    $("btn-req-detail-ok").addEventListener("click", closeReqDetail);
    $("modal-req-detail").addEventListener("click", (e) => {
      if (e.target === $("modal-req-detail")) closeReqDetail();
    });
    $("btn-req-detail-copy").addEventListener("click", () => {
      if (state.detailPromptText) copyText(state.detailPromptText, "原始提示词已复制");
    });

    // Admin Auth Modal (LAN)
    const submitAdminAuth = () => {
      const btn = $("btn-admin-auth-submit");
      withBusy(
        btn,
        async () => {
          const token = ($("admin-auth-input").value || "").trim();
          if (!token) {
            toast("请输入管理密码", "warn");
            return;
          }
          state.adminToken = token;
          sessionStorage.setItem("db2api_admin_token", token);
          try {
            const ov = await api("/api/admin/overview", { suppressAuthModal: true });
            state.overview = ov;
            syncOverviewApiKeyState(ov);
            state.authBlocked = false;
            $("admin-auth-input").value = "";
            closeModal("modal-admin-auth");
            toast("管理鉴权通过", "ok");
            applyServerMeta(ov);
            renderSidebar(ov);
            if (state.activeTab !== "account" && state.activeTab !== "models") {
              loadModels({ force: true });
            }
            switchTab(state.activeTab);
            checkUpdates(false, true);
            scheduleNextPoll();
          } catch (err) {
            state.adminToken = "";
            sessionStorage.removeItem("db2api_admin_token");
            toast(`鉴权失败: ${err.message}`, "err");
            $("admin-auth-input").focus();
          }
        },
        "验证中…"
      );
    };
    $("btn-admin-auth-submit").addEventListener("click", submitAdminAuth);
    $("admin-auth-input").addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter") submitAdminAuth();
    });

    // Lightbox & global Escape dismissal
    $("lightbox-close").addEventListener("click", closeLightbox);
    $("modal-lightbox").addEventListener("click", (e) => {
      if (e.target === $("modal-lightbox")) closeLightbox();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      $("acc-dropdown").classList.remove("open");
      setMobileSidebarOpen(false);
      if ($("modal-lightbox").classList.contains("open")) {
        closeLightbox();
      } else if ($("modal-req-detail").classList.contains("open")) {
        closeReqDetail();
      } else if ($("modal-import").classList.contains("open")) {
        closeImport();
      }
    });

    // Unload cleanup (object URLs + unsaved config guard)
    window.addEventListener("pagehide", () => {
      revokeGalleryObjectUrls();
      disconnectLogStream(false);
      stopPolling();
    });
    window.addEventListener("beforeunload", (e) => {
      revokeGalleryObjectUrls();
      if (state.configDirty) {
        e.preventDefault();
        e.returnValue = "";
      }
    });

    // Visibility-aware polling & SSE management (no background timer idling)
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        stopPolling();
        disconnectLogStream(false);
        return;
      }
      if (state.authBlocked) return;
      state.logSseBackoffIdx = 0;
      if (state.activeTab === "logs") {
        pollOverview();
        pollLogs(true, { connectAfter: true });
        scheduleNextPoll();
      } else {
        runPollTick();
      }
    });

    // Startup: probe auth status BEFORE starting any business polls or SSE
    bootstrapAuthAndStart();
  }

  document.addEventListener("DOMContentLoaded", init);
})();

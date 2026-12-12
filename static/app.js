(() => {
  "use strict";

  const state = {
    activeTab: localStorage.getItem("db2api_tab") || "account",
    theme: localStorage.getItem("db2api_theme") || "light",
    overview: null,
    models: [],
    defaultImageModel: "seedream-5.5",
    logSeq: 0,
    allLogs: [],
    activeSnippet: "client",
    chatHistory: [],
    drawing: false,
    chatting: false,
    updateInfo: null,
    checkingUpdate: false,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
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
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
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
    const init = {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    };
    const resp = await fetch(path, init);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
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
    switch (state.activeTab) {
      case "logs":
        pollLogs(false);
        break;
      case "account":
        loadAccount();
        break;
      case "access":
        renderAccess();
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

  async function pollLogs(incremental = true) {
    try {
      const since = incremental ? state.logSeq : 0;
      const res = await api(`/api/admin/logs?since_seq=${since}&limit=500`);
      if (!incremental) {
        state.allLogs = res.entries || [];
      } else if (res.entries && res.entries.length) {
        state.allLogs.push(...res.entries);
        if (state.allLogs.length > 900) {
          state.allLogs = state.allLogs.slice(-900);
        }
      }
      state.logSeq = res.latest_seq || state.logSeq;
      if (state.activeTab === "logs") {
        renderLogs();
      }
    } catch {
      /* ignore transient poll error */
    }
  }

  function renderLogs() {
    const level = $("log-level").value;
    const source = $("log-source").value;
    const q = ($("log-search").value || "").trim().toLowerCase();
    const box = $("log-container");

    const filtered = state.allLogs.filter((e) => {
      if (level !== "ALL" && e.level !== level) return false;
      if (source !== "all" && e.source !== source) return false;
      if (q && !e.message.toLowerCase().includes(q) && !e.source.includes(q)) return false;
      return true;
    });

    if (!filtered.length) {
      box.innerHTML = `<div class="muted" style="padding:16px 4px;">暂无匹配的日志记录</div>`;
      return;
    }

    box.innerHTML = filtered
      .map(
        (e) =>
          `<div class="log-line"><span class="log-ts">${esc(e.time)}</span> <span class="log-lvl-${esc(e.level)}">[${esc(e.level)}]</span> <span class="log-src">[${esc(e.source)}]</span> ${esc(e.message)}</div>`
      )
      .join("");

    if ($("log-autoscroll").checked) {
      box.scrollTop = box.scrollHeight;
    }
  }

  // ---------------- 2. 账户 ----------------

  async function loadAccount() {
    try {
      const [accData, modelsData] = await Promise.all([
        api("/api/admin/account"),
        api("/api/admin/models"),
      ]);
      state.models = modelsData.models || [];
      state.defaultImageModel = modelsData.default_image_model || "seedream-5.5";
      renderAccount(accData);
    } catch (err) {
      toast(`加载账户失败: ${err.message}`, "err");
    }
  }

  function renderAccount(data) {
    const acc = data.account || {};
    const w = data.worker || {};
    const enabledCount = state.models.filter((m) => m.enabled).length || 9;
    const filterQ = ($("acc-filter").value || "").trim().toLowerCase();
    const statusFilter = $("acc-status-filter").value;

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
    chPill.textContent = `Camoufox 独立指纹 · ${modeMap[w.transport] || "页面内直连"} · 标签页 ${w.tabs_open || 0}/${w.tabs_target || 2}`;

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
              <button class="ghost-icon-btn" title="从豆包桌面客户端重新提取" onclick="window.__ui.extractSession()">↻</button>
              <button class="ghost-icon-btn" title="手动粘贴替换 Cookie" onclick="window.__ui.openImport()">✎</button>
              <button class="ghost-icon-btn" title="重启内置浏览器" onclick="window.__ui.restartWorker()">⟳</button>
            </div>
          </td>
        </tr>`;
      }
    }

    // Slots table
    const slots = w.slots || [];
    $("acc-tabs-summary").textContent = w.ready
      ? `运行时长 ${fmtDuration(w.uptime_s)} · 空闲时自动补齐并发标签页`
      : `当前状态：${w.state || "stopped"}`;
    const slotsBody = $("acc-slots-body");
    if (!slots.length) {
      slotsBody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:22px;">
        ${w.state === "starting" ? "正在启动内置浏览器并打开第 1 个标签页，通常需要 35~75 秒…" : "浏览器未运行，点击左下角“启动服务”即可开启"}
      </td></tr>`;
    } else {
      slotsBody.innerHTML = slots
        .map((s) => {
          const idBadge = s.has_identity
            ? `<span class="badge badge-ok">已捕获身份</span>`
            : `<span class="badge badge-warn">待捕获</span>`;
          const stBadge = s.busy
            ? `<span class="badge badge-blue">执行中 (${s.elapsed_s}s)</span>`
            : `<span class="badge badge-ok">空闲就绪</span>`;
          const taskText = s.busy
            ? `#${esc(s.task_id)} · ${esc(s.model)} (${esc(s.mode)})`
            : "等待分配请求";
          return `<tr>
            <td class="row-title">标签页 #${s.index}</td>
            <td>${idBadge}</td>
            <td>${s.turns} 轮</td>
            <td>${stBadge}</td>
            <td style="text-align:right;" class="mono muted">${taskText}</td>
          </tr>`;
        })
        .join("");
    }
  }

  // ---------------- 3. 接入 ----------------

  function renderAccess() {
    const ov = state.overview;
    if (!ov) return;
    const v1 = ov.listen.v1_url;
    const base = ov.listen.base_url;
    const apiKey = (ov.config && ov.config.api_key) || "";
    const keyShown = apiKey || "sk-doubao-local";

    $("acc-v1-url").textContent = v1;
    $("acc-img-url").textContent = `${base}/v1/images/generations`;
    if (apiKey) {
      $("acc-key-status").textContent = "已启用密钥校验";
      $("acc-key-status").style.color = "var(--success)";
      $("acc-key-hint").textContent = `客户端必须填写已配置的 API Key（长度 ${apiKey.length} 位）`;
    } else {
      $("acc-key-status").textContent = "免密模式（仅本机推荐）";
      $("acc-key-status").style.color = "var(--text)";
      $("acc-key-hint").textContent = "客户端随便填任意非空字符串（如 sk-doubao）即可通过";
    }

    const snippets = {
      client: `【Cherry Studio / NextChat / SillyTavern / OpenAI 兼容客户端】

API 类型 / 提供商 : OpenAI 兼容 (OpenAI Compatible)
API 地址 (Base URL): ${v1}
API 密钥 (API Key) : ${keyShown}

常用生图模型 ID:
  - seedream-5.5       （最新 Seedream 5.5，走每日免费额度）
  - seedream-5.0-pro   （Seedream 5.0 Pro 高画质版）
  - seedream-5.0-flash （Seedream 5.0 快速版）
  - work               （工作模式智能体生图，消耗账号积分，不受每日免费次数限制）

常用对话模型 ID:
  - doubao             （支持流式输出 stream=true）`,

      "curl-img": `curl -X POST "${v1}/images/generations" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${keyShown}" \\
  -d '{
    "model": "seedream-5.5",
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
    model="seedream-5.5",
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
    } catch (err) {
      toast(`加载模型目录失败: ${err.message}`, "err");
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

    tbody.innerHTML = list
      .map((m) => {
        const aliases = (m.aliases || []).length
          ? `别名: ${(m.aliases || []).join(", ")}`
          : m.description;
        const defTag = m.is_default
          ? `<span class="badge badge-ok" style="margin-left:6px;">默认生图</span>`
          : "";
        const setDefBtn =
          (m.kind === "image" || m.kind === "work") && !m.is_default
            ? `<button class="btn btn-sm" onclick="window.__ui.setDefaultModel('${esc(m.id)}')">设为默认</button>`
            : "";
        return `<tr>
          <td>
            <div class="row-title mono">${esc(m.id)}${defTag}</div>
            <div class="row-sub">${esc(m.description)}${m.aliases && m.aliases.length ? " · " + esc(aliases) : ""}</div>
          </td>
          <td class="mono">${esc(m.backend)}</td>
          <td>${billingBadge(m)}</td>
          <td class="muted">${m.requests || 0} 次 · ${m.avg_latency_s || 0}s</td>
          <td>
            <div class="row-actions" style="gap:10px;">
              ${setDefBtn}
              <label class="switch" title="启用或停用该模型">
                <input type="checkbox" ${m.enabled ? "checked" : ""} onchange="window.__ui.toggleModel('${esc(m.id)}', this.checked)" />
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

    $("req-kpi-active").textContent = `${active.length} / ${w.queue_depth || 0}`;
    $("req-kpi-tabs").textContent = `浏览器标签页 ${w.tabs_open || 0}/${w.tabs_target || 2}（繁忙 ${w.tabs_busy || 0}）`;
    $("req-kpi-cdhits").textContent = String(cd.total_hits || 0);
    $("req-kpi-restarts").textContent = `${w.restart_count || 0} 次`;
    $("req-kpi-uptime").textContent = `崩溃次数 ${w.crash_count || 0} · 运行 ${fmtDuration(w.uptime_s)}`;

    $("active-req-count").textContent = `${active.length} 条`;
    const activeBody = $("active-req-tbody");
    if (!active.length) {
      activeBody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:18px;">当前没有正在执行的请求</td></tr>`;
    } else {
      activeBody.innerHTML = active
        .map(
          (a) => `<tr>
          <td class="mono">#${esc(a.id)}</td>
          <td><span class="badge badge-blue">${esc(a.kind)}</span> <span class="mono">${esc(a.model)}</span></td>
          <td class="mono">${esc(a.ratio)}</td>
          <td>${esc(a.prompt_preview)}</td>
          <td style="text-align:right;" class="mono">${a.elapsed_s}s</td>
        </tr>`
        )
        .join("");
    }

    const recentBody = $("recent-req-tbody");
    if (!recent.length) {
      recentBody.innerHTML = `<tr><td colspan="6" class="muted" style="text-align:center;padding:22px;">暂无历史请求记录</td></tr>`;
    } else {
      recentBody.innerHTML = recent
        .map((r) => {
          let st = `<span class="badge badge-ok">成功 200</span>`;
          if (r.status === "rate_limited") {
            st = `<span class="badge badge-warn">限流 ${r.http_status}</span>`;
          } else if (r.status !== "ok") {
            st = `<span class="badge badge-err">失败 ${r.http_status}</span>`;
          }
          const resInfo =
            r.status === "ok"
              ? `${r.duration_s}s` +
                (r.images_count ? ` · ${r.images_count}张图` : " · 文本") +
                (r.credits_est ? ` · ~${r.credits_est}积分` : "")
              : `${r.duration_s}s`;
          const summary = r.error ? `[错误] ${r.error}` : r.prompt_preview;
          return `<tr>
            <td>
              <div class="mono" style="font-size:12px;">${esc((r.finished_time || "").slice(5))}</div>
              <div class="row-sub mono">#${esc(r.id)}</div>
            </td>
            <td>
              <div class="mono" style="font-weight:600;">${esc(r.model)}</div>
              <div class="row-sub">比例: ${esc(r.ratio || "auto")}</div>
            </td>
            <td class="mono muted">${esc(r.transport)}</td>
            <td>${st}</td>
            <td class="mono">${esc(resInfo)}</td>
            <td style="max-width:300px;word-break:break-word;font-size:12px;" class="${r.error ? "muted" : ""}">${esc(summary)}</td>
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
    $("u-total-req").textContent = `累计总请求 ${tot.requests || 0} 次（对话 ${tot.chat_turns || 0} 次）`;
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
      $("cfg-host").value = c.host ?? "127.0.0.1";
      $("cfg-port").value = c.port ?? 2077;
      $("cfg-apikey").value = c.api_key ?? "";
      $("cfg-pages").value = c.pages ?? 2;
      $("cfg-transport").value = c.transport ?? "auto";
      $("cfg-headless").checked = Boolean(c.headless);
      $("cfg-autorestart").checked = Boolean(c.auto_restart);
      $("cfg-reuse-conv").checked = Boolean(c.reuse_conversation);
      $("cfg-reuse-max-turns").value = c.reuse_max_turns ?? 20;
      $("cfg-def-model").value = c.default_image_model ?? "seedream-5.5";
      $("cfg-force-ratio").value = c.force_image_ratio ?? "";
      $("cfg-effort").value = c.default_reasoning_effort ?? "low";
      $("cfg-img-timeout").value = c.image_timeout ?? 240;
      $("cfg-chat-timeout").value = c.chat_timeout ?? 240;
      $("cfg-cooldown").value = c.cooldown_seconds ?? 120;
      $("cfg-credit-unit").value = c.work_credit_per_image ?? 12.71;
    } catch (err) {
      toast(`读取配置失败: ${err.message}`, "err");
    }
  }

  async function saveConfigForm() {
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
      default_image_model: $("cfg-def-model").value,
      force_image_ratio: $("cfg-force-ratio").value,
      default_reasoning_effort: $("cfg-effort").value,
      image_timeout: Number($("cfg-img-timeout").value),
      chat_timeout: Number($("cfg-chat-timeout").value),
      cooldown_seconds: Number($("cfg-cooldown").value),
      work_credit_per_image: Number($("cfg-credit-unit").value),
    };
    try {
      const res = await api("/api/admin/config", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      toast("配置已保存到 config.json", "ok");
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
    const size = $("pg-img-size").value;
    const n = Number($("pg-img-n").value) || 1;
    const effort = $("pg-img-effort").value;

    state.drawing = true;
    const btn = $("btn-pg-draw");
    const timerEl = $("pg-img-timer");
    const box = $("pg-img-result");
    btn.disabled = true;
    btn.textContent = "正在生成中…";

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
      });
      const data = await resp.json();
      if (!resp.ok || data.error) {
        const msg = data.detail || (data.error && data.error.message) || `HTTP ${resp.status}`;
        throw new Error(msg);
      }

      const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
      const imgs = data.data || [];
      timerEl.textContent = `生成完成 · 共 ${imgs.length} 张 · 耗时 ${elapsed}s · 后端 ${data.backend || model}`;

      box.innerHTML = `<div class="img-gallery">${imgs
        .map((item, idx) => {
          const src = item.b64_json ? `data:image/png;base64,${item.b64_json}` : item.url;
          return `<div class="img-card">
            <img src="${src}" alt="generated-${idx}" onclick="window.__ui.openLightbox(this.src)" />
            <div class="img-card-bar">
              <span>#${idx + 1} · ${esc(data.backend || model)} (${esc(size)})</span>
              <a class="btn btn-sm" href="${src}" download="doubao_${Date.now()}_${idx + 1}.png">保存图片</a>
            </div>
          </div>`;
        })
        .join("")}</div>`;
      pollOverview();
    } catch (err) {
      timerEl.textContent = "生成失败";
      box.innerHTML = `<div class="banner banner-warn" style="margin:0;"><span>${esc(err.message)}</span></div>`;
      toast(err.message, "err");
    } finally {
      clearInterval(tick);
      state.drawing = false;
      btn.disabled = false;
      btn.textContent = "开始生成图片";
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
    $("btn-pg-chat-send").disabled = true;

    let reply = "";
    try {
      const resp = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({
          model: $("pg-chat-model").value,
          messages: state.chatHistory,
          stream: true,
        }),
      });
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.detail || `HTTP ${resp.status}`);
      }

      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      botBubble.textContent = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const parts = buf.split("\n\n");
        buf = parts.pop() || "";
        for (const block of parts) {
          for (const line of block.split("\n")) {
            if (!line.startsWith("data:")) continue;
            const raw = line.slice(5).trim();
            if (!raw || raw === "[DONE]") continue;
            const parsed = JSON.parse(raw);
            if (parsed.error) throw new Error(parsed.error.message);
            const piece = parsed.choices?.[0]?.delta?.content || "";
            if (piece) {
              reply += piece;
              botBubble.textContent = reply;
              chatBox.scrollTop = chatBox.scrollHeight;
            }
          }
        }
      }
      if (!reply) botBubble.textContent = "(空回复)";
      state.chatHistory.push({ role: "assistant", content: reply });
    } catch (err) {
      botBubble.textContent = `[请求出错] ${err.message}`;
      state.chatHistory.pop();
    } finally {
      state.chatting = false;
      $("btn-pg-chat-send").disabled = false;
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
      } catch (err) {
        toast(`设置失败: ${err.message}`, "err");
      }
    },

    async clearCooldown() {
      await api("/api/admin/cooldown/clear", { method: "POST" });
      toast("已解除风控冷却", "ok");
      loadRequests();
      pollOverview();
    },

    openLightbox(src) {
      $("lightbox-img").src = src;
      $("lightbox-download").href = src;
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
      const url = (state.overview && state.overview.listen.base_url) || window.location.origin;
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
      await api(`/api/admin/worker/${action}`, { method: "POST" });
      toast(action === "stop" ? "正在停止工作服务…" : "正在启动工作服务…", "ok");
      setTimeout(pollOverview, 350);
    });

    $("btn-worker-restart").addEventListener("click", () => window.__ui.restartWorker());

    // Logs
    $("btn-logs-clear").addEventListener("click", async () => {
      await api("/api/admin/logs/clear", { method: "POST" });
      state.allLogs = [];
      renderLogs();
    });
    ["log-search", "log-level", "log-source"].forEach((id) =>
      $(id).addEventListener("input", renderLogs)
    );

    // Account
    $("btn-acc-refresh-state").addEventListener("click", () => {
      pollOverview();
      loadAccount();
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
      $(id).addEventListener("input", loadAccount)
    );

    // Import Modal
    const closeImport = () => $("modal-import").classList.remove("open");
    $("btn-import-close").addEventListener("click", closeImport);
    $("btn-import-cancel").addEventListener("click", closeImport);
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
        loadAccount();
      } catch (err) {
        toast(err.message, "err");
      }
    });

    // Access
    $("btn-copy-v1").addEventListener("click", () => copyText($("acc-v1-url").textContent));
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
      await api("/api/admin/requests/clear", { method: "POST" });
      toast("历史请求记录已清空", "ok");
      loadRequests();
    });

    // Usage
    $("btn-usage-refresh").addEventListener("click", loadUsage);
    $("btn-usage-reset").addEventListener("click", async () => {
      if (!confirm("确定要清空所有历史用量统计吗？")) return;
      const res = await api("/api/admin/usage/reset", { method: "POST" });
      renderUsage(res);
      toast("用量统计已重置", "ok");
    });

    // Config
    $("btn-cfg-reload").addEventListener("click", loadConfigForm);
    $("btn-cfg-save").addEventListener("click", saveConfigForm);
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

    $("btn-pg-chat-send").addEventListener("click", runPlaygroundChat);
    $("pg-chat-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        runPlaygroundChat();
      }
    });
    $("btn-pg-chat-clear").addEventListener("click", () => {
      state.chatHistory = [];
      $("pg-chat-box").innerHTML = `<div class="chat-msg assistant">对话已清空，发一句话开始新测试吧。</div>`;
    });

    // Version & Updates
    const btnCheckUpdate = $("btn-check-update");
    if (btnCheckUpdate) {
      btnCheckUpdate.addEventListener("click", () => checkUpdates(true, false));
    }

    // Lightbox
    $("lightbox-close").addEventListener("click", () => $("modal-lightbox").classList.remove("open"));
    $("modal-lightbox").addEventListener("click", (e) => {
      if (e.target === $("modal-lightbox")) $("modal-lightbox").classList.remove("open");
    });

    // Initial load & background polling
    pollOverview().then(() => switchTab(state.activeTab));
    pollLogs(false);
    checkUpdates(false, true);

    setInterval(() => {
      pollOverview();
      if (state.activeTab === "logs") pollLogs(true);
      if (state.activeTab === "requests") loadRequests();
      if (state.activeTab === "account") loadAccount();
    }, 2200);
  }

  document.addEventListener("DOMContentLoaded", init);
})();

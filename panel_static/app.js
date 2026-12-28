(function () {
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  function syncViewportHeight() {
    const h = (tg && tg.viewportHeight) ? tg.viewportHeight : window.innerHeight;
    if (h > 0) {
      document.documentElement.style.setProperty("--app-vh", `${h}px`);
    }
  }
  if (tg) {
    tg.ready();
    tg.expand();
    syncViewportHeight();
    tg.onEvent("viewportChanged", () => {
      syncViewportHeight();
      if (state.termMode === "pty") {
        schedulePtyFit();
      }
    });
  } else {
    syncViewportHeight();
  }

  const MIN_FONT_DELTA = -8;
  const state = {
    initData: tg ? tg.initData : "",
    sessionToken: "",
    activeTab: "monitor",
    termMode: "runner", // "runner" | "pty"
    history: [], // { cpu, ram }
    snippets: [],
    editingSnippetId: null,
    tasks: [],
    editingTaskId: null,
    runnerWs: null,
    runnerRunning: false,
    runnerCmdHistory: [],
    runnerHistIdx: -1,
    ptyWs: null,
    ptyTerm: null,
    ptyFit: null,
    ptyReady: false,
    ptyKbdLocked: false,
    ptyPingTimer: null,
    runnerPingTimer: null,
    ptyReconnectTimer: null,
    runnerReconnectTimer: null,
    ptyLastPong: 0,
    runnerLastPong: 0,
    manualPtyClose: false,
    manualRunnerClose: false,
    pendingPtyCommands: [],
    ptyKeys: [],
    diskLimits: { local_gb: 15, u3_gb: 10 },
    editingKeyIndex: null,
    fontDelta: 0, // -8 (smallest) .. 0 (default: 13px PTY / 12px SHELL)
    termFullscreen: false,
    metricsTimer: null,
    logsTimer: null,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);
  const toastEl = $("toast");

  function showToast(msg, ms = 2600) {
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    clearTimeout(toastEl._timer);
    toastEl._timer = setTimeout(() => toastEl.classList.remove("show"), ms);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  const BASE_PATH = window.location.pathname.replace(/\/+$/, "").replace(/\/index\.html$/, "");

  function apiUrl(subpath) {
    return `${BASE_PATH}${subpath}`;
  }

  async function apiFetch(subpath, options = {}) {
    const authHeaders = {};
    if (state.initData) authHeaders["X-Telegram-Init-Data"] = state.initData;
    if (state.sessionToken) authHeaders["X-Panel-Session"] = state.sessionToken;
    const headers = Object.assign(authHeaders, options.headers || {});
    if (options.body && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(apiUrl(subpath), { cache: "no-store", ...options, headers });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function wsAuthPayload() {
    return {
      type: "auth",
      initData: state.initData,
      sessionToken: state.sessionToken,
    };
  }

  function wsUrl(subpath) {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}${BASE_PATH}${subpath}`;
  }

  function hydrateBootstrapConfig(me) {
    const keybar = $("runnerKeybar");
    const prevBtn = $("runnerPrevBtn");
    if (keybar && Array.isArray(me.quickCommands)) {
      keybar.querySelectorAll("[data-insert]").forEach((el) => el.remove());
      me.quickCommands.forEach((item) => {
        const btn = document.createElement("button");
        btn.className = "btn";
        btn.dataset.insert = item.cmd;
        btn.textContent = item.label;
        btn.addEventListener("click", () => {
          $("runnerInput").value = item.cmd;
          $("runnerInput").focus();
        });
        keybar.insertBefore(btn, prevBtn);
      });
    }
    const logSel = $("logSourceSelect");
    if (logSel && Array.isArray(me.logSources)) {
      logSel.innerHTML = me.logSources
        .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.label)}</option>`)
        .join("");
    }
    if (Array.isArray(me.ptyKeys) && me.ptyKeys.length) {
      state.ptyKeys = me.ptyKeys;
    } else {
      state.ptyKeys = getDefaultPtyKeys();
    }
    if (me.diskLimits && typeof me.diskLimits === "object") {
      state.diskLimits = {
        local_gb: Number(me.diskLimits.local_gb) || 15,
        u3_gb: Number(me.diskLimits.u3_gb) || 10,
      };
    }
    renderPtyKeybar();
  }

  // ── Init & Auth ───────────────────────────────────────────
  async function initApp() {
    const params = new URLSearchParams(window.location.search);
    const kbToken = params.get("k") || "";
    if (kbToken && window.history && window.history.replaceState) {
      window.history.replaceState({}, "", `${BASE_PATH}/`);
    }

    const savedDelta = Number(localStorage.getItem("panel_font_delta"));
    if (!Number.isNaN(savedDelta)) {
      state.fontDelta = Math.max(MIN_FONT_DELTA, Math.min(0, savedDelta));
    }
    applyTerminalFontSize();

    if (!state.initData && !kbToken) {
      $("authStatus").textContent =
        "Откройте эту страницу через кнопку Mini App внутри Telegram-бота.";
      return;
    }
    try {
      let me;
      if (state.initData) {
        me = await apiFetch("/api/me");
      } else {
        me = await apiFetch("/api/auth/kb", {
          method: "POST",
          body: JSON.stringify({ token: kbToken }),
        });
        state.sessionToken = me.sessionToken || "";
      }
      const name = me.user.username ? `@${me.user.username}` : `ID ${me.user.id}`;
      $("adminBadge").textContent = name;
      hydrateBootstrapConfig(me);
      $("authOverlay").classList.add("hidden");

      await Promise.all([loadMetrics(), loadSnippets(), loadBotStatus(), loadLogs()]);
      state.metricsTimer = setInterval(() => {
        if (state.activeTab === "monitor") loadMetrics();
      }, 2500);
    } catch (err) {
      $("authStatus").textContent = `Доступ запрещён: ${err.message}`;
      $("statusDot").classList.add("offline");
    }
  }

  // ── Tabs ──────────────────────────────────────────────────
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.tab;
      switchTab(tab);
    });
  });

  function switchTab(tab) {
    state.activeTab = tab;
    document.body.classList.toggle("tab-terminal-active", tab === "terminal");
    document.body.classList.toggle("tab-fm-active", tab === "fm");
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    if (tab === "monitor") loadMetrics();
    if (tab === "terminal") {
      if (state.termMode === "runner") ensureRunnerWs();
      else ensurePtyWs();
      updateTermWsBadge();
    }
    if (tab === "snippets") loadSnippets();
    if (tab === "fm") ensureFmInitialized();
    if (tab === "bot") {
      loadBotStatus();
      loadLogs();
    }
  }

  $("refreshAllBtn").addEventListener("click", () => {
    if (state.activeTab === "monitor") loadMetrics();
    else if (state.activeTab === "snippets") loadSnippets();
    else if (state.activeTab === "fm") {
      loadFmPanel(0, true);
      loadFmPanel(1, true);
      loadFmUsage(true);
    }
    else if (state.activeTab === "bot") {
      loadBotStatus();
      loadLogs();
    }
    showToast("Обновлено");
  });

  // ── Resources Monitor ─────────────────────────────────────
  function fmtBytes(bytes) {
    if (bytes == null) return "--";
    const gb = bytes / (1024 ** 3);
    if (gb >= 1) return `${gb.toFixed(2)} GB`;
    const mb = bytes / (1024 ** 2);
    return `${mb.toFixed(0)} MB`;
  }

  function fmtUptime(sec) {
    if (!sec) return "--";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    return d > 0 ? `${d}д ${h}ч ${m}м` : `${h}ч ${m}м`;
  }

  function setBar(el, pct) {
    const p = Math.max(0, Math.min(100, pct || 0));
    el.style.width = `${p}%`;
    el.classList.remove("warn", "danger");
    if (p >= 85) el.classList.add("danger");
    else if (p >= 65) el.classList.add("warn");
  }

  async function loadMetrics() {
    try {
      const data = await apiFetch("/api/metrics");
      $("statusDot").classList.remove("offline");
      const c = data.container || {};
      const sys = c.system || {};
      const mem = c.memory || {};
      const st = c.storage || {};
      const psi = c.pressure || {};

      $("headerSub").textContent = `${sys.os || "Linux"} · ${sys.hostname || ""}`;
      $("uptimeBadge").textContent = `Uptime: ${fmtUptime(sys.container_uptime_sec)}`;

      // CPU
      const cpuPct = Number(data.cpu_pct || 0);
      $("cpuValue").textContent = `${cpuPct.toFixed(1)}%`;
      const cpuInfo = c.cpu || {};
      const cpuLimit = cpuInfo.quota_cpus ? `${Number(cpuInfo.quota_cpus).toFixed(2)} vCPU` : "без лимита";
      $("cpuSub").textContent = `Лимит: ${cpuLimit}`;
      const cpuAvg10 = psi.cpu && psi.cpu.some ? psi.cpu.some.avg10 : 0;
      $("cpuPsi").textContent = `PSI ${Number(cpuAvg10).toFixed(1)}%`;
      setBar($("cpuBar"), cpuPct);

      // RAM
      const wsBytes = mem.working_set_bytes ?? mem.current_bytes ?? 0;
      const limitBytes = mem.limit_bytes || 1;
      const ramPct = (wsBytes / limitBytes) * 100;
      $("ramValue").textContent = `${fmtBytes(wsBytes)} / ${fmtBytes(limitBytes)}`;
      $("ramPct").textContent = `${ramPct.toFixed(1)}%`;
      $("ramSub").textContent = `Пик: ${fmtBytes(mem.peak_bytes)} · Кэш: ${fmtBytes(mem.reclaimable_bytes)}`;
      setBar($("ramBar"), ramPct);

      // Disk
      const usedDisk = st.container_usage ? st.container_usage.used_bytes : 0;
      const diskLimit = st.disk_limit_bytes || 1;
      const diskPct = (usedDisk / diskLimit) * 100;
      $("diskValue").textContent = `${fmtBytes(usedDisk)} / ${fmtBytes(diskLimit)}`;
      $("diskPct").textContent = `${diskPct.toFixed(1)}%`;
      $("diskSub").textContent = `Свободно: ${fmtBytes(st.container_available_bytes)} · Inodes: ${st.container_usage ? st.container_usage.inodes : "--"}`;
      setBar($("diskBar"), diskPct);

      // Sparkline history
      state.history.push({ cpu: cpuPct, ram: ramPct });
      if (state.history.length > 36) state.history.shift();
      renderChart();

      // Services
      const svc = data.services || {};
      $("servicesGrid").innerHTML = Object.entries(svc)
        .map(([k, item]) => {
          const label = item.label || k;
          const up = Boolean(item.running);
          const pidText = item.pid ? ` (${item.pid})` : "";
          return `<span class="badge ${up ? "ok" : "err"}">${up ? "●" : "○"} ${escapeHtml(label)}${pidText}</span>`;
        })
        .join("");

      $("tunnelInfo").textContent = data.tunnel_url ? `Tunnel: ${data.tunnel_url}` : "Tunnel URL недоступен";

      // Processes
      const procs = data.processes || [];
      $("procTableBody").innerHTML = procs
        .map(
          (p) =>
            `<tr>
              <td class="mono">${p.pid}</td>
              <td class="mono">${escapeHtml(p.cmd)}</td>
              <td>${p.cpu.toFixed(1)}%</td>
              <td>${p.rss_mb.toFixed(1)} MB</td>
            </tr>`
        )
        .join("");
    } catch (err) {
      $("statusDot").classList.add("offline");
    }
  }

  function renderChart() {
    const svg = $("historyChart");
    const pts = state.history;
    if (pts.length < 2) {
      svg.innerHTML = `<text x="12" y="58" fill="#94a3b8" font-size="12">Сбор точек графика...</text>`;
      return;
    }
    const w = 600;
    const h = 110;
    const pad = 8;
    const toPoints = (key) =>
      pts
        .map((p, i) => {
          const x = pad + (i / (pts.length - 1)) * (w - pad * 2);
          const y = h - pad - (Math.max(0, Math.min(100, p[key])) / 100) * (h - pad * 2);
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        })
        .join(" ");

    svg.innerHTML = `
      <line x1="0" y1="28" x2="600" y2="28" stroke="rgba(148,163,184,0.12)" stroke-dasharray="4 4"/>
      <line x1="0" y1="56" x2="600" y2="56" stroke="rgba(148,163,184,0.12)" stroke-dasharray="4 4"/>
      <line x1="0" y1="84" x2="600" y2="84" stroke="rgba(148,163,184,0.12)" stroke-dasharray="4 4"/>
      <polyline fill="none" stroke="#38bdf8" stroke-width="2.2" points="${toPoints("cpu")}"/>
      <polyline fill="none" stroke="#5eead4" stroke-width="2.2" points="${toPoints("ram")}"/>
      <text x="10" y="16" fill="#38bdf8" font-size="11">CPU %</text>
      <text x="62" y="16" fill="#5eead4" font-size="11">RAM %</text>
    `;
  }

  function fitPtyExact() {
    const term = state.ptyTerm;
    const box = $("ptyContainer");
    if (!term || !box || box.clientWidth <= 0 || box.clientHeight <= 0) return;

    const cell = term._core && term._core._renderService && term._core._renderService.dimensions
      ? term._core._renderService.dimensions.css.cell
      : null;

    if (cell && cell.width > 0 && cell.height > 0) {
      const cols = Math.max(2, Math.floor(box.clientWidth / cell.width));
      const rows = Math.max(1, Math.floor(box.clientHeight / cell.height));
      if (term.cols !== cols || term.rows !== rows) {
        if (term._core && term._core._renderService) {
          term._core._renderService.clear();
        }
        term.resize(cols, rows);
      }
    } else if (state.ptyFit) {
      state.ptyFit.fit();
    }
  }

  function schedulePtyFit() {
    if (!state.ptyTerm || state.termMode !== "pty") return;
    const runFit = () => {
      if (state.termMode === "pty" && state.ptyTerm) {
        fitPtyExact();
        sendPtyResize();
      }
    };
    requestAnimationFrame(() => {
      requestAnimationFrame(runFit);
    });
    setTimeout(runFit, 80);
  }

  function applyTerminalFontSize() {
    const runnerPx = 12 + state.fontDelta;
    const ptyPx = 13 + state.fontDelta;
    const out = $("runnerOutput");
    if (out) out.style.fontSize = `${runnerPx}px`;
    if (state.ptyTerm) {
      state.ptyTerm.options.fontSize = ptyPx;
      schedulePtyFit();
    }
    $("fontDecBtn").disabled = state.fontDelta <= MIN_FONT_DELTA;
    $("fontIncBtn").disabled = state.fontDelta >= 0;
  }

  function focusPtyIfUnlocked() {
    if (!state.ptyKbdLocked && state.ptyTerm) {
      state.ptyTerm.focus();
    }
  }

  function applyPtyKbdLock() {
    const btn = $("ptyKbdLockBtn");
    if (btn) {
      btn.textContent = state.ptyKbdLocked ? "🔒" : "🔓";
      btn.classList.toggle("active-toggle", state.ptyKbdLocked);
      btn.title = state.ptyKbdLocked ? "Разблокировать экранную клавиатуру" : "Заблокировать экранную клавиатуру";
    }
    const ta = state.ptyTerm && state.ptyTerm.textarea;
    if (ta) {
      if (state.ptyKbdLocked) {
        ta.readOnly = true;
        ta.setAttribute("inputmode", "none");
        ta.tabIndex = -1;
        ta.blur();
      } else {
        ta.readOnly = false;
        ta.removeAttribute("inputmode");
        ta.tabIndex = 0;
      }
    }
  }

  $("fontDecBtn").addEventListener("click", () => {
    if (state.fontDelta > MIN_FONT_DELTA) {
      state.fontDelta -= 1;
      localStorage.setItem("panel_font_delta", String(state.fontDelta));
      applyTerminalFontSize();
      if (state.termMode === "pty") focusPtyIfUnlocked();
    }
  });

  $("fontIncBtn").addEventListener("click", () => {
    if (state.fontDelta < 0) {
      state.fontDelta += 1;
      localStorage.setItem("panel_font_delta", String(state.fontDelta));
      applyTerminalFontSize();
      if (state.termMode === "pty") focusPtyIfUnlocked();
    }
  });

  $("termFullscreenBtn").addEventListener("click", () => {
    state.termFullscreen = !state.termFullscreen;
    document.body.classList.toggle("term-fullscreen", state.termFullscreen);
    $("termFullscreenBtn").classList.toggle("active-toggle", state.termFullscreen);
    schedulePtyFit();
    setTimeout(focusPtyIfUnlocked, 60);
  });

  // ── Terminal Mode Switcher ────────────────────────────────
  $("modeRunnerBtn").addEventListener("click", () => setTermMode("runner"));
  $("modePtyBtn").addEventListener("click", () => {
    if (state.termMode === "pty") {
      reconnectPty();
    } else {
      setTermMode("pty");
    }
  });

  function updateTermWsBadge() {
    const ptyBtn = $("modePtyBtn");
    if (!ptyBtn) return;
    ptyBtn.classList.remove("ws-connected", "ws-connecting", "ws-disconnected");
    if (state.ptyReady) {
      ptyBtn.classList.add("ws-connected");
      ptyBtn.title = "PTY активен — нажмите, чтобы переподключить";
    } else if (state.ptyWs && state.ptyWs.readyState === WebSocket.CONNECTING) {
      ptyBtn.classList.add("ws-connecting");
      ptyBtn.title = "Подключение PTY...";
    } else {
      ptyBtn.classList.add("ws-disconnected");
      ptyBtn.title = "PTY отключён — нажмите, чтобы подключить";
    }
  }

  function reconnectPty() {
    clearTimeout(state.ptyReconnectTimer);
    clearInterval(state.ptyPingTimer);
    if (state.ptyWs) {
      state.manualPtyClose = true;
      try { state.ptyWs.close(); } catch (_) {}
      state.ptyWs = null;
    }
    state.ptyReady = false;
    ensurePtyWs();
    showToast("Переподключение PTY...");
  }

  function setTermMode(mode) {
    state.termMode = mode;
    $("modeRunnerBtn").classList.toggle("active", mode === "runner");
    $("modePtyBtn").classList.toggle("active", mode === "pty");
    $("runnerPanel").classList.toggle("active", mode === "runner");
    $("ptyPanel").classList.toggle("active", mode === "pty");

    if (mode === "runner") {
      ensureRunnerWs();
    } else {
      ensurePtyWs();
      schedulePtyFit();
    }
    updateTermWsBadge();
  }

  // ── Terminal Mode 1: Mobile Command Runner ────────────────
  function appendRunnerEl(text, cls = "") {
    const out = $("runnerOutput");
    const span = document.createElement("span");
    if (cls) span.className = cls;
    span.textContent = text;
    out.appendChild(span);
    out.scrollTop = out.scrollHeight;
  }

  function ensureRunnerWs() {
    if (state.runnerWs && (state.runnerWs.readyState === WebSocket.OPEN || state.runnerWs.readyState === WebSocket.CONNECTING)) {
      return;
    }
    clearTimeout(state.runnerReconnectTimer);
    clearInterval(state.runnerPingTimer);
    state.manualRunnerClose = false;

    const ws = new WebSocket(wsUrl("/api/ws/runner"));
    state.runnerWs = ws;
    updateTermWsBadge();

    ws.onopen = () => {
      state.runnerLastPong = Date.now();
      ws.send(JSON.stringify(wsAuthPayload()));
    };

    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "pong") {
        state.runnerLastPong = Date.now();
        return;
      }
      if (msg.type === "auth_ok" || msg.type === "ready") {
        state.runnerLastPong = Date.now();
        updateTermWsBadge();
        if (msg.cwd) $("runnerCwd").textContent = `cwd: ${msg.cwd}`;
        clearInterval(state.runnerPingTimer);
        state.runnerPingTimer = setInterval(() => {
          if (state.runnerWs !== ws || ws.readyState !== WebSocket.OPEN) return;
          if (Date.now() - state.runnerLastPong > 35000) {
            try { ws.close(); } catch (_) {}
            return;
          }
          try { ws.send(JSON.stringify({ type: "ping" })); } catch (_) {}
        }, 15000);
      } else if (msg.type === "output") {
        state.runnerLastPong = Date.now();
        appendRunnerEl(msg.data);
      } else if (msg.type === "error") {
        appendRunnerEl(`\n[ERROR] ${msg.message}\n`, "runner-line-err");
      } else if (msg.type === "done") {
        state.runnerRunning = false;
        $("runnerStopBtn").disabled = true;
        $("runnerSendBtn").disabled = false;
        if (msg.cwd) $("runnerCwd").textContent = `cwd: ${msg.cwd}`;
        appendRunnerEl(`\n[exit ${msg.code} · ${msg.duration_ms}ms]\n`, "runner-line-meta");
      }
    };

    ws.onclose = () => {
      clearInterval(state.runnerPingTimer);
      state.runnerRunning = false;
      $("runnerStopBtn").disabled = true;
      $("runnerSendBtn").disabled = false;
      if (state.runnerWs === ws) state.runnerWs = null;
      updateTermWsBadge();
      if (!state.manualRunnerClose && state.activeTab === "terminal" && state.termMode === "runner") {
        clearTimeout(state.runnerReconnectTimer);
        state.runnerReconnectTimer = setTimeout(() => {
          if (state.activeTab === "terminal" && state.termMode === "runner") ensureRunnerWs();
        }, 2000);
      }
    };
  }

  function runInRunner(cmd) {
    const trimmed = (cmd || "").trim();
    if (!trimmed) return;
    ensureRunnerWs();
    if (!state.runnerWs || state.runnerWs.readyState !== WebSocket.OPEN) {
      setTimeout(() => runInRunner(trimmed), 250);
      return;
    }
    if (state.runnerRunning) {
      showToast("Дождитесь завершения текущей команды или нажмите Stop");
      return;
    }
    state.runnerCmdHistory.unshift(trimmed);
    if (state.runnerCmdHistory.length > 50) state.runnerCmdHistory.pop();
    state.runnerHistIdx = -1;

    appendRunnerEl(`\n$ ${trimmed}\n`, "runner-line-cmd");
    state.runnerRunning = true;
    $("runnerStopBtn").disabled = false;
    $("runnerSendBtn").disabled = true;
    state.runnerWs.send(JSON.stringify({ type: "exec", command: trimmed }));
  }

  $("runnerForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const val = $("runnerInput").value;
    $("runnerInput").value = "";
    runInRunner(val);
  });

  $("runnerStopBtn").addEventListener("click", () => {
    if (state.runnerWs && state.runnerWs.readyState === WebSocket.OPEN) {
      state.runnerWs.send(JSON.stringify({ type: "signal", sig: "SIGINT" }));
    }
  });

  $("runnerClearBtn").addEventListener("click", () => {
    $("runnerOutput").innerHTML = "";
  });

  $("runnerPrevBtn").addEventListener("click", () => {
    if (!state.runnerCmdHistory.length) return;
    state.runnerHistIdx = Math.min(state.runnerCmdHistory.length - 1, state.runnerHistIdx + 1);
    $("runnerInput").value = state.runnerCmdHistory[state.runnerHistIdx];
    $("runnerInput").focus();
  });

  document.querySelectorAll("[data-insert]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("runnerInput").value = btn.dataset.insert;
      $("runnerInput").focus();
    });
  });

  function attachPtyTouchScroll(term, box) {
    if (!term || !box) return;

    let active = false;
    let engaged = false;
    let scrollMode = "none";
    let startX = 0;
    let startY = 0;
    let lastY = 0;
    let lastX = 0;
    let lastTime = 0;
    let accum = 0;
    let velocity = 0; // px/ms, >0 = drag up (scroll down)
    let momentumRaf = 0;

    function stopMomentum() {
      if (momentumRaf) {
        cancelAnimationFrame(momentumRaf);
        momentumRaf = 0;
      }
    }

    function getCellMetrics() {
      const dims = term._core && term._core._renderService && term._core._renderService.dimensions;
      const cell = dims && dims.css ? dims.css.cell : null;
      return {
        width: (cell && cell.width > 0) ? cell.width : 8,
        height: (cell && cell.height > 0) ? cell.height : 16,
      };
    }

    function getScrollMode() {
      if (term.modes && term.modes.mouseTrackingMode && term.modes.mouseTrackingMode !== "none") {
        return "mouse";
      }
      if (term.buffer && term.buffer.active && term.buffer.active.type === "alternate") {
        return "arrows";
      }
      return "none";
    }

    function getStepPx(mode) {
      const cell = getCellMetrics();
      if (mode === "mouse") {
        return Math.max(16, Math.round(cell.height * 1.8));
      }
      return Math.max(12, Math.round(cell.height));
    }

    function emitWheelStep(direction, clientX, clientY, mode) {
      if (!state.ptyWs || state.ptyWs.readyState !== WebSocket.OPEN) return;
      if (mode === "mouse") {
        const cms = term._core && term._core.coreMouseService;
        const target = box.querySelector(".xterm-screen") || term.element || box;
        if (cms && typeof cms.triggerMouseEvent === "function") {
          const rect = target.getBoundingClientRect();
          const cell = getCellMetrics();
          const x = Math.max(0, Math.min(Math.max(0, rect.width - 1), clientX - rect.left));
          const y = Math.max(0, Math.min(Math.max(0, rect.height - 1), clientY - rect.top));
          const col = Math.max(0, Math.min((term.cols || 1) - 1, Math.floor(x / cell.width)));
          const row = Math.max(0, Math.min((term.rows || 1) - 1, Math.floor(y / cell.height)));
          cms.triggerMouseEvent({
            col,
            row,
            x: Math.round(x),
            y: Math.round(y),
            button: 4, // WHEEL
            action: direction > 0 ? 1 : 0, // 1 = down, 0 = up
            ctrl: false,
            alt: false,
            shift: false,
          });
          return;
        }
        target.dispatchEvent(new WheelEvent("wheel", {
          bubbles: true,
          cancelable: true,
          deltaY: direction > 0 ? 100 : -100,
          clientX,
          clientY,
        }));
        return;
      }
      if (mode === "arrows") {
        sendPtySeq(direction > 0 ? "\x1b[B" : "\x1b[A");
      }
    }

    box.addEventListener("touchstart", (ev) => {
      stopMomentum();
      if (!ev.touches || ev.touches.length !== 1) {
        active = false;
        engaged = false;
        return;
      }
      scrollMode = getScrollMode();
      if (scrollMode === "none") {
        active = false;
        engaged = false;
        return;
      }
      const t = ev.touches[0];
      active = true;
      engaged = false;
      startX = lastX = t.clientX;
      startY = lastY = t.clientY;
      lastTime = performance.now();
      accum = 0;
      velocity = 0;
    }, { passive: true });

    box.addEventListener("touchmove", (ev) => {
      if (!active || !ev.touches || ev.touches.length !== 1) return;
      const mode = getScrollMode();
      if (mode === "none") {
        active = false;
        engaged = false;
        return;
      }
      scrollMode = mode;

      const t = ev.touches[0];
      const now = performance.now();
      const totalDx = t.clientX - startX;
      const totalDy = t.clientY - startY;

      if (!engaged) {
        if (Math.abs(totalDy) < 8) return;
        if (Math.abs(totalDy) <= Math.abs(totalDx) * 1.15) {
          active = false;
          return;
        }
        engaged = true;
      }

      ev.preventDefault();

      const dy = lastY - t.clientY; // >0 = drag up = scroll down
      const dt = Math.max(1, now - lastTime);
      const instVel = dy / dt;
      velocity = velocity * 0.45 + instVel * 0.55;

      lastX = t.clientX;
      lastY = t.clientY;
      lastTime = now;
      accum += dy;

      const step = getStepPx(scrollMode);
      let steps = 0;
      while (Math.abs(accum) >= step && steps < 12) {
        const dir = accum > 0 ? 1 : -1;
        emitWheelStep(dir, lastX, lastY, scrollMode);
        accum -= dir * step;
        steps += 1;
      }
    }, { passive: false });

    function finishTouch() {
      if (!active) return;
      const wasEngaged = engaged;
      const mode = scrollMode;
      const v0 = velocity;
      const px = lastX;
      const py = lastY;
      active = false;
      engaged = false;

      if (!wasEngaged || mode === "none" || Math.abs(v0) < 0.35) return;

      let vel = Math.max(-2.5, Math.min(2.5, v0));
      let prev = performance.now();
      let momAccum = 0;
      const step = getStepPx(mode);

      const tick = (now) => {
        if (state.termMode !== "pty" || getScrollMode() !== mode) {
          momentumRaf = 0;
          return;
        }
        const dt = Math.min(40, Math.max(1, now - prev));
        prev = now;
        momAccum += vel * dt;

        let steps = 0;
        while (Math.abs(momAccum) >= step && steps < 6) {
          const dir = momAccum > 0 ? 1 : -1;
          emitWheelStep(dir, px, py, mode);
          momAccum -= dir * step;
          steps += 1;
        }

        vel *= Math.pow(0.91, dt / 16.67);
        if (Math.abs(vel) < 0.08) {
          momentumRaf = 0;
          return;
        }
        momentumRaf = requestAnimationFrame(tick);
      };
      momentumRaf = requestAnimationFrame(tick);
    }

    box.addEventListener("touchend", finishTouch, { passive: true });
    box.addEventListener("touchcancel", () => {
      active = false;
      engaged = false;
      stopMomentum();
    }, { passive: true });
  }

  // ── Terminal Mode 2: Interactive PTY (xterm.js) ───────────
  function ensurePtyWs() {
    if (!state.ptyTerm && window.Terminal) {
      const term = new window.Terminal({
        cursorBlink: true,
        fontSize: 13 + state.fontDelta,
        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
        theme: {
          background: "#050811",
          foreground: "#e8eefc",
          cursor: "#5eead4",
        },
      });
      const fitAddon = window.FitAddon ? new window.FitAddon.FitAddon() : null;
      if (fitAddon) term.loadAddon(fitAddon);
      term.open($("ptyContainer"));
      state.ptyTerm = term;
      state.ptyFit = fitAddon;
      fitPtyExact();
      attachPtyTouchScroll(term, $("ptyContainer"));

      if (term.textarea) {
        term.textarea.addEventListener("focus", () => {
          if (state.ptyKbdLocked) {
            term.textarea.blur();
          }
        });
      }
      applyPtyKbdLock();

      term.onData((data) => {
        if (state.ptyWs && state.ptyWs.readyState === WebSocket.OPEN) {
          state.ptyWs.send(JSON.stringify({ type: "input", data }));
        }
      });

      term.attachCustomKeyEventHandler((ev) => {
        if (ev.type !== "keydown") return true;
        const isCopyShortcut =
          ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && ev.key.toLowerCase() === "c") ||
          ((ev.ctrlKey || ev.metaKey) && !ev.shiftKey && ev.key.toLowerCase() === "c" && term.hasSelection());
        if (isCopyShortcut && term.hasSelection()) {
          copyToClipboard(term.getSelection()).then((ok) => {
            showToast(ok ? "Выделение скопировано" : "Не удалось скопировать");
          });
          return false;
        }
        return true;
      });

      const fitPtyBox = () => {
        if (state.termMode === "pty" && state.ptyTerm) {
          fitPtyExact();
          sendPtyResize();
        }
      };

      window.addEventListener("resize", () => {
        syncViewportHeight();
        fitPtyBox();
      });

      if (window.ResizeObserver) {
        const ro = new ResizeObserver(() => fitPtyBox());
        ro.observe($("ptyContainer"));
      }
    }

    if (state.ptyWs && (state.ptyWs.readyState === WebSocket.OPEN || state.ptyWs.readyState === WebSocket.CONNECTING)) {
      return;
    }
    clearTimeout(state.ptyReconnectTimer);
    clearInterval(state.ptyPingTimer);
    state.manualPtyClose = false;

    const ws = new WebSocket(wsUrl("/api/ws/pty"));
    state.ptyWs = ws;
    state.ptyReady = false;
    updateTermWsBadge();

    ws.onopen = () => {
      state.ptyLastPong = Date.now();
      ws.send(JSON.stringify(wsAuthPayload()));
    };

    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "pong") {
        state.ptyLastPong = Date.now();
        return;
      }
      if (msg.type === "auth_ok") {
        state.ptyReady = true;
        state.ptyLastPong = Date.now();
        updateTermWsBadge();
        fitPtyExact();
        sendPtyResize();
        focusPtyIfUnlocked();
        setTimeout(flushPendingPtyCommands, 80);
        clearInterval(state.ptyPingTimer);
        state.ptyPingTimer = setInterval(() => {
          if (state.ptyWs !== ws || ws.readyState !== WebSocket.OPEN) return;
          if (Date.now() - state.ptyLastPong > 35000) {
            try { ws.close(); } catch (_) {}
            return;
          }
          try { ws.send(JSON.stringify({ type: "ping" })); } catch (_) {}
        }, 15000);
      } else if (msg.type === "output") {
        state.ptyLastPong = Date.now();
        state.ptyTerm && state.ptyTerm.write(msg.data);
      } else if (msg.type === "error") {
        state.ptyTerm && state.ptyTerm.writeln(`\r\n\x1b[31m[ERROR] ${msg.message}\x1b[0m`);
      }
    };

    ws.onclose = () => {
      clearInterval(state.ptyPingTimer);
      state.ptyReady = false;
      if (state.ptyWs === ws) state.ptyWs = null;
      updateTermWsBadge();
      if (!state.manualPtyClose && state.activeTab === "terminal" && state.termMode === "pty") {
        clearTimeout(state.ptyReconnectTimer);
        state.ptyReconnectTimer = setTimeout(() => {
          if (state.activeTab === "terminal" && state.termMode === "pty") ensurePtyWs();
        }, 2000);
      }
    };
  }

  function flushPendingPtyCommands() {
    if (!state.ptyReady || !state.ptyWs || state.ptyWs.readyState !== WebSocket.OPEN) return;
    while (state.pendingPtyCommands.length) {
      const cmd = state.pendingPtyCommands.shift();
      state.ptyWs.send(JSON.stringify({ type: "input", data: `${cmd}\r` }));
    }
  }

  function runInPty(cmd) {
    const trimmed = (cmd || "").trim();
    if (!trimmed) return;
    state.pendingPtyCommands.push(trimmed);
    ensurePtyWs();
    flushPendingPtyCommands();
  }

  function sendPtyResize() {
    if (!state.ptyTerm || !state.ptyWs || state.ptyWs.readyState !== WebSocket.OPEN) return;
    state.ptyWs.send(JSON.stringify({
      type: "resize",
      cols: state.ptyTerm.cols || 80,
      rows: state.ptyTerm.rows || 24,
    }));
  }

  async function copyToClipboard(text) {
    if (!text) return false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (_) {}
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch (_) {
      return false;
    }
  }

  function readPtyBufferText(maxLines = 400) {
    if (!state.ptyTerm || !state.ptyTerm.buffer || !state.ptyTerm.buffer.active) return "";
    const buf = state.ptyTerm.buffer.active;
    const total = buf.length;
    const start = Math.max(0, total - maxLines);
    const lines = [];
    for (let i = start; i < total; i += 1) {
      const line = buf.getLine(i);
      if (line) lines.push(line.translateToString(true));
    }
    while (lines.length && lines[lines.length - 1] === "") {
      lines.pop();
    }
    return lines.join("\n");
  }

  function closePtyBufferModal() {
    $("ptyBufferModal").classList.remove("open");
    focusPtyIfUnlocked();
  }

  $("ptyCopyBtn").addEventListener("click", async () => {
    if (state.termMode === "runner") {
      const sel = window.getSelection ? String(window.getSelection()) : "";
      if (sel) {
        const ok = await copyToClipboard(sel);
        showToast(ok ? "Выделение скопировано" : "Не удалось скопировать");
        return;
      }
      const shellText = ($("runnerOutput").innerText || "").trim();
      $("ptyBufferText").value = shellText || "(вывод пуст)";
      $("ptyBufferModal").classList.add("open");
      const ta = $("ptyBufferText");
      ta.scrollTop = ta.scrollHeight;
      return;
    }
    if (state.ptyTerm && state.ptyTerm.hasSelection()) {
      const ok = await copyToClipboard(state.ptyTerm.getSelection());
      showToast(ok ? "Выделение скопировано" : "Не удалось скопировать");
      return;
    }
    const text = readPtyBufferText(400);
    $("ptyBufferText").value = text || "(буфер пуст)";
    $("ptyBufferModal").classList.add("open");
    const ta = $("ptyBufferText");
    ta.scrollTop = ta.scrollHeight;
  });

  $("closePtyBufferModal").addEventListener("click", closePtyBufferModal);
  $("closePtyBufferBtn").addEventListener("click", closePtyBufferModal);

  $("ptySelectAllBtn").addEventListener("click", () => {
    const ta = $("ptyBufferText");
    ta.focus();
    ta.select();
    if (ta.setSelectionRange) ta.setSelectionRange(0, ta.value.length);
  });

  $("ptyCopyAllBtn").addEventListener("click", async () => {
    const ok = await copyToClipboard($("ptyBufferText").value);
    showToast(ok ? "Буфер скопирован" : "Выделите текст вручную и скопируйте");
  });

  // ── PTY Text Compose Modal ────────────────────────────────
  const savedComposeEnter = localStorage.getItem("panel_pty_compose_enter");
  if (savedComposeEnter !== null && $("ptyComposeEnter")) {
    $("ptyComposeEnter").checked = savedComposeEnter === "1";
  }
  if ($("ptyComposeEnter")) {
    $("ptyComposeEnter").addEventListener("change", () => {
      localStorage.setItem("panel_pty_compose_enter", $("ptyComposeEnter").checked ? "1" : "0");
    });
  }

  function openPtyComposeModal() {
    $("ptyComposeModal").classList.add("open");
    const ta = $("ptyComposeText");
    setTimeout(() => {
      ta.focus();
      const len = ta.value.length;
      if (ta.setSelectionRange) ta.setSelectionRange(len, len);
    }, 30);
  }

  function closePtyComposeModal() {
    $("ptyComposeModal").classList.remove("open");
    if (state.termMode === "pty") focusPtyIfUnlocked();
  }

  function sendPtyComposeText() {
    const ta = $("ptyComposeText");
    const raw = ta.value || "";
    const addEnter = Boolean($("ptyComposeEnter") && $("ptyComposeEnter").checked);
    if (!raw && !addEnter) {
      showToast("Введите текст");
      return;
    }
    if (state.termMode === "runner") {
      if (addEnter) {
        ta.value = "";
        closePtyComposeModal();
        runInRunner(raw);
      } else {
        $("runnerInput").value = raw;
        ta.value = "";
        closePtyComposeModal();
        $("runnerInput").focus();
      }
      return;
    }
    if (!state.ptyReady || !state.ptyWs || state.ptyWs.readyState !== WebSocket.OPEN) {
      ensurePtyWs();
      showToast("PTY не подключён — переподключаю...");
      return;
    }
    let payload = raw.replace(/\r\n/g, "\r").replace(/\n/g, "\r");
    if (addEnter && !payload.endsWith("\r")) {
      payload += "\r";
    }
    state.ptyWs.send(JSON.stringify({ type: "input", data: payload }));
    ta.value = "";
    closePtyComposeModal();
    showToast("Отправлено в терминал", 1200);
  }

  $("ptyComposeBtn").addEventListener("click", openPtyComposeModal);
  $("closePtyComposeModal").addEventListener("click", closePtyComposeModal);
  $("cancelPtyComposeBtn").addEventListener("click", closePtyComposeModal);
  $("ptyComposeClearBtn").addEventListener("click", () => {
    const ta = $("ptyComposeText");
    ta.value = "";
    ta.focus();
  });
  $("ptyComposeSendBtn").addEventListener("click", sendPtyComposeText);
  $("ptyComposeText").addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
      ev.preventDefault();
      sendPtyComposeText();
    }
  });

  $("ptyClearBtn").addEventListener("click", () => {
    if (state.ptyTerm) {
      state.ptyTerm.clear();
      focusPtyIfUnlocked();
    }
  });

  $("ptyKbdLockBtn").addEventListener("click", () => {
    state.ptyKbdLocked = !state.ptyKbdLocked;
    applyPtyKbdLock();
    if (!state.ptyKbdLocked) {
      focusPtyIfUnlocked();
    }
    showToast(state.ptyKbdLocked ? "Экранная клавиатура заблокирована" : "Экранная клавиатура разблокирована");
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && state.activeTab === "terminal") {
      if (state.termMode === "pty") ensurePtyWs();
      else ensureRunnerWs();
    }
  });

  window.addEventListener("online", () => {
    if (state.activeTab === "terminal") {
      if (state.termMode === "pty") ensurePtyWs();
      else ensureRunnerWs();
    }
  });

  function getDefaultPtyKeys() {
    return [
      { id: "k_ctrl_c", label: "Ctrl+C", seq: "\\x03", repeat: false },
      { id: "k_tab", label: "Tab", seq: "\\t", repeat: false },
      { id: "k_esc", label: "Esc", seq: "\\x1b", repeat: false },
      { id: "k_up", label: "↑", seq: "\\x1b[A", repeat: true },
      { id: "k_down", label: "↓", seq: "\\x1b[B", repeat: true },
      { id: "k_left", label: "←", seq: "\\x1b[D", repeat: true },
      { id: "k_right", label: "→", seq: "\\x1b[C", repeat: true },
    ];
  }

  function decodeKeySeq(seq) {
    let out = "";
    for (let i = 0; i < seq.length; i += 1) {
      if (seq[i] === "\\" && i + 1 < seq.length) {
        const nxt = seq[i + 1];
        if (nxt === "x" && i + 3 < seq.length && /^[0-9a-fA-F]{2}$/.test(seq.slice(i + 2, i + 4))) {
          out += String.fromCharCode(parseInt(seq.slice(i + 2, i + 4), 16));
          i += 3;
          continue;
        }
        if (nxt === "e") { out += "\x1b"; i += 1; continue; }
        if (nxt === "t") { out += "\t"; i += 1; continue; }
        if (nxt === "r") { out += "\r"; i += 1; continue; }
        if (nxt === "n") { out += "\n"; i += 1; continue; }
        if (nxt === "\\") { out += "\\"; i += 1; continue; }
      }
      out += seq[i];
    }
    return out;
  }

  function buildComboResult(mod, key) {
    if (!key) return null;
    const baseMap = {
      Tab: { seq: "\\t", label: "Tab" },
      Esc: { seq: "\\x1b", label: "Esc" },
      Enter: { seq: "\\r", label: "Enter" },
      Space: { seq: " ", label: "Space" },
      Backspace: { seq: "\\x7f", label: "Bksp" },
      Up: { seq: "\\x1b[A", label: "↑" },
      Down: { seq: "\\x1b[B", label: "↓" },
      Left: { seq: "\\x1b[D", label: "←" },
      Right: { seq: "\\x1b[C", label: "→" },
      Home: { seq: "\\x1b[H", label: "Home" },
      End: { seq: "\\x1b[F", label: "End" },
      PgUp: { seq: "\\x1b[5~", label: "PgUp" },
      PgDn: { seq: "\\x1b[6~", label: "PgDn" },
      F1: { seq: "\\x1bOP", label: "F1" },
      F2: { seq: "\\x1bOQ", label: "F2" },
      F3: { seq: "\\x1bOR", label: "F3" },
      F4: { seq: "\\x1bOS", label: "F4" },
      F5: { seq: "\\x1b[15~", label: "F5" },
      F10: { seq: "\\x1b[21~", label: "F10" },
      F12: { seq: "\\x1b[24~", label: "F12" },
    };

    if (/^[A-Z]$/.test(key)) {
      const code = key.charCodeAt(0) - 64; // A=1..Z=26
      const hex = "\\x" + code.toString(16).padStart(2, "0");
      if (mod === "ctrl") return { seq: hex, label: `Ctrl+${key}` };
      if (mod === "alt") return { seq: `\\x1b${key.toLowerCase()}`, label: `Alt+${key}` };
      if (mod === "ctrl+alt") return { seq: `\\x1b${hex}`, label: `Ctrl+Alt+${key}` };
      if (mod === "shift") return { seq: key, label: key };
      return { seq: key.toLowerCase(), label: key.toLowerCase() };
    }

    if (key === "Tab" && mod === "shift") {
      return { seq: "\\x1b[Z", label: "Shift+Tab" };
    }

    const base = baseMap[key];
    if (!base) return null;
    if (mod === "alt") return { seq: `\\x1b${base.seq}`, label: `Alt+${base.label}` };
    if (mod === "ctrl" && ["Up", "Down", "Left", "Right"].includes(key)) {
      const suffix = base.seq.slice(-1);
      return { seq: `\\x1b[1;5${suffix}`, label: `Ctrl+${base.label}` };
    }
    if (mod === "ctrl" && key === "Space") {
      return { seq: "\\x00", label: "Ctrl+Space" };
    }
    return base;
  }

  let activeKeyRepeatCleanup = null;

  function stopActiveKeyRepeat() {
    if (typeof activeKeyRepeatCleanup === "function") {
      activeKeyRepeatCleanup();
      activeKeyRepeatCleanup = null;
    }
  }

  window.addEventListener("blur", stopActiveKeyRepeat);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") stopActiveKeyRepeat();
  });

  function sendPtySeq(rawSeq) {
    let seq = decodeKeySeq(rawSeq);
    if (state.ptyTerm && state.ptyTerm.modes && state.ptyTerm.modes.applicationCursorKeysMode) {
      const appMap = {
        "\x1b[A": "\x1bOA",
        "\x1b[B": "\x1bOB",
        "\x1b[C": "\x1bOC",
        "\x1b[D": "\x1bOD",
        "\x1b[H": "\x1bOH",
        "\x1b[F": "\x1bOF",
      };
      if (appMap[seq]) seq = appMap[seq];
    }
    if (state.ptyWs && state.ptyWs.readyState === WebSocket.OPEN) {
      state.ptyWs.send(JSON.stringify({ type: "input", data: seq }));
      focusPtyIfUnlocked();
    }
  }

  function renderPtyKeybar() {
    const bar = $("ptyKeybar");
    if (!bar) return;
    stopActiveKeyRepeat();
    bar.innerHTML = state.ptyKeys
      .map(
        (k, idx) =>
          `<button class="btn" data-pty-idx="${idx}" title="${escapeHtml(k.seq)}">${escapeHtml(k.label)}</button>`
      )
      .join("");

    bar.oncontextmenu = (e) => e.preventDefault();

    bar.querySelectorAll("[data-pty-idx]").forEach((btn) => {
      btn.addEventListener("contextmenu", (e) => e.preventDefault());

      const item = state.ptyKeys[Number(btn.dataset.ptyIdx)];
      if (!item) return;

      let holdTimer = null;
      let repeatTimer = null;
      let startX = 0;
      let startY = 0;
      let moved = false;
      let didRepeat = false;
      let touchActive = false;
      let suppressClickUntil = 0;

      const cleanup = () => {
        clearTimeout(holdTimer);
        clearInterval(repeatTimer);
        holdTimer = null;
        repeatTimer = null;
        btn.classList.remove("key-held");
        if (activeKeyRepeatCleanup === cleanup) {
          activeKeyRepeatCleanup = null;
        }
      };

      const startHold = (x, y) => {
        stopActiveKeyRepeat();
        moved = false;
        didRepeat = false;
        startX = x;
        startY = y;
        activeKeyRepeatCleanup = cleanup;

        if (item.repeat) {
          holdTimer = setTimeout(() => {
            if (moved) return;
            didRepeat = true;
            suppressClickUntil = Date.now() + 600;
            btn.classList.add("key-held");
            sendPtySeq(item.seq);
            repeatTimer = setInterval(() => {
              if (moved) {
                cleanup();
                return;
              }
              suppressClickUntil = Date.now() + 600;
              sendPtySeq(item.seq);
            }, 75);
          }, 340);
        }
      };

      const checkMove = (x, y) => {
        if (Math.hypot(x - startX, y - startY) > 14) {
          moved = true;
          cleanup();
        }
      };

      btn.addEventListener("touchstart", (ev) => {
        touchActive = true;
        if (ev.touches && ev.touches[0]) {
          startHold(ev.touches[0].clientX, ev.touches[0].clientY);
        }
      }, { passive: true });

      btn.addEventListener("touchmove", (ev) => {
        if (ev.touches && ev.touches[0]) {
          checkMove(ev.touches[0].clientX, ev.touches[0].clientY);
        }
      }, { passive: true });

      btn.addEventListener("touchend", (ev) => {
        const shouldSendTap = touchActive && !moved && !didRepeat;
        touchActive = false;
        cleanup();
        if (shouldSendTap) {
          ev.preventDefault();
          suppressClickUntil = Date.now() + 500;
          sendPtySeq(item.seq);
        } else if (didRepeat) {
          suppressClickUntil = Date.now() + 500;
        }
      });

      btn.addEventListener("touchcancel", () => {
        touchActive = false;
        cleanup();
      });

      btn.addEventListener("click", () => {
        if (Date.now() < suppressClickUntil) return;
        sendPtySeq(item.seq);
      });

      if (item.repeat) {
        btn.addEventListener("mousedown", (ev) => {
          if (ev.button === 0 && !touchActive) {
            startHold(ev.clientX, ev.clientY);
          }
        });
        btn.addEventListener("mousemove", (ev) => {
          if (!touchActive && (holdTimer || repeatTimer)) checkMove(ev.clientX, ev.clientY);
        });
        btn.addEventListener("mouseup", () => {
          if (didRepeat) suppressClickUntil = Date.now() + 350;
          cleanup();
        });
        btn.addEventListener("mouseleave", cleanup);
      }
    });
  }

  ["runnerKeybar", "ptyPanel"].forEach((id) => {
    const el = $(id);
    if (el) {
      el.addEventListener("contextmenu", (e) => {
        if (e.target.closest(".keybar, .pty-fixed-actions")) {
          e.preventDefault();
        }
      });
    }
  });

  async function savePtyKeysToServer(nextKeys) {
    const data = await apiFetch("/api/prefs/pty-keys", {
      method: "PUT",
      body: JSON.stringify({ ptyKeys: nextKeys }),
    });
    state.ptyKeys = data.ptyKeys || nextKeys;
    renderPtyKeybar();
    renderKeysConfigList();
  }

  function resetKeyForm() {
    state.editingKeyIndex = null;
    $("keyFormTitle").textContent = "Добавить кнопку";
    $("saveKeyBtn").textContent = "Добавить";
    $("cancelEditKeyBtn").style.display = "none";
    $("keyComboMod").value = "none";
    $("keyComboKey").value = "";
    $("keyLabelInput").value = "";
    $("keySeqInput").value = "";
    $("keyRepeatInput").checked = false;
  }

  function renderKeysConfigList() {
    const list = $("ptyKeysList");
    if (!list) return;
    if (!state.ptyKeys.length) {
      list.innerHTML = `<div class="kpi-sub">Кнопок нет. Добавьте кнопку ниже.</div>`;
      return;
    }
    list.innerHTML = state.ptyKeys
      .map(
        (k, idx) => `
        <div class="key-item">
          <div class="key-item-info">
            <span class="key-item-label">${escapeHtml(k.label)}</span>
            <span class="badge mono">${escapeHtml(k.seq)}</span>
            ${k.repeat ? `<span class="badge info" title="Долгое нажатие">↻</span>` : ""}
          </div>
          <div class="key-item-actions">
            <button class="btn btn-sm" data-key-up="${idx}" ${idx === 0 ? "disabled" : ""} title="Вверх">▲</button>
            <button class="btn btn-sm" data-key-down="${idx}" ${idx === state.ptyKeys.length - 1 ? "disabled" : ""} title="Вниз">▼</button>
            <button class="btn btn-sm" data-key-edit="${idx}" title="Редактировать">✏️</button>
            <button class="btn btn-danger btn-sm" data-key-del="${idx}" title="Удалить">🗑</button>
          </div>
        </div>`
      )
      .join("");

    list.querySelectorAll("[data-key-up]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const idx = Number(btn.dataset.keyUp);
        if (idx <= 0) return;
        const copy = state.ptyKeys.slice();
        [copy[idx - 1], copy[idx]] = [copy[idx], copy[idx - 1]];
        try { await savePtyKeysToServer(copy); } catch (e) { showToast(e.message); }
      });
    });

    list.querySelectorAll("[data-key-down]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const idx = Number(btn.dataset.keyDown);
        if (idx >= state.ptyKeys.length - 1) return;
        const copy = state.ptyKeys.slice();
        [copy[idx], copy[idx + 1]] = [copy[idx + 1], copy[idx]];
        try { await savePtyKeysToServer(copy); } catch (e) { showToast(e.message); }
      });
    });

    list.querySelectorAll("[data-key-edit]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.keyEdit);
        const item = state.ptyKeys[idx];
        if (!item) return;
        state.editingKeyIndex = idx;
        $("keyFormTitle").textContent = `Редактировать: ${item.label}`;
        $("saveKeyBtn").textContent = "Сохранить";
        $("cancelEditKeyBtn").style.display = "inline-flex";
        $("keyLabelInput").value = item.label;
        $("keySeqInput").value = item.seq;
        $("keyRepeatInput").checked = Boolean(item.repeat);
      });
    });

    list.querySelectorAll("[data-key-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const idx = Number(btn.dataset.keyDel);
        const copy = state.ptyKeys.filter((_, i) => i !== idx);
        if (state.editingKeyIndex === idx) resetKeyForm();
        try { await savePtyKeysToServer(copy); } catch (e) { showToast(e.message); }
      });
    });
  }

  function applyComboToInputs() {
    const res = buildComboResult($("keyComboMod").value, $("keyComboKey").value);
    if (!res) return;
    $("keySeqInput").value = res.seq;
    if (state.editingKeyIndex === null || !$("keyLabelInput").value.trim()) {
      $("keyLabelInput").value = res.label;
    }
  }

  $("keyComboMod").addEventListener("change", applyComboToInputs);
  $("keyComboKey").addEventListener("change", applyComboToInputs);

  $("termKeysConfigBtn").addEventListener("click", () => {
    resetKeyForm();
    renderKeysConfigList();
    $("keysConfigModal").classList.add("open");
  });

  function closeKeysConfigModal() {
    $("keysConfigModal").classList.remove("open");
    if (state.termMode === "pty") focusPtyIfUnlocked();
  }

  $("closeKeysConfigModal").addEventListener("click", closeKeysConfigModal);
  $("doneKeysConfigBtn").addEventListener("click", closeKeysConfigModal);
  $("cancelEditKeyBtn").addEventListener("click", resetKeyForm);

  $("saveKeyBtn").addEventListener("click", async () => {
    const label = $("keyLabelInput").value.trim();
    const seq = $("keySeqInput").value;
    const repeat = $("keyRepeatInput").checked;
    if (!label || !seq) {
      showToast("Укажите название и SEQ");
      return;
    }
    const copy = state.ptyKeys.slice();
    if (state.editingKeyIndex !== null && copy[state.editingKeyIndex]) {
      copy[state.editingKeyIndex] = { ...copy[state.editingKeyIndex], label, seq, repeat };
    } else {
      copy.push({ id: `k_${Date.now().toString(36)}`, label, seq, repeat });
    }
    try {
      await savePtyKeysToServer(copy);
      resetKeyForm();
      showToast("Клавиши обновлены");
    } catch (e) {
      showToast(`Ошибка: ${e.message}`);
    }
  });

  $("resetKeysBtn").addEventListener("click", async () => {
    if (!confirm("Сбросить кнопки PTY к стандартному набору?")) return;
    try {
      await savePtyKeysToServer(getDefaultPtyKeys());
      resetKeyForm();
      showToast("Сброшено по умолчанию");
    } catch (e) {
      showToast(`Ошибка: ${e.message}`);
    }
  });

  // ── Snippets CRUD ─────────────────────────────────────────
  async function loadSnippets() {
    try {
      const data = await apiFetch(`/api/snippets?_ts=${Date.now()}`);
      state.snippets = data.snippets || [];
      renderCategoryFilter();
      renderSnippets();
    } catch (err) {
      showToast(`Ошибка загрузки сниппетов: ${err.message}`);
    }
  }

  function renderCategoryFilter() {
    const sel = $("snippetCategoryFilter");
    const prev = sel.value;
    const cats = [...new Set(state.snippets.map((s) => s.category || "Общее"))].sort();
    sel.innerHTML = `<option value="">Все категории</option>` +
      cats.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
    if (cats.includes(prev)) sel.value = prev;
  }

  function renderSnippets() {
    const q = $("snippetSearch").value.trim().toLowerCase();
    const cat = $("snippetCategoryFilter").value;
    const filtered = state.snippets.filter((s) => {
      if (cat && s.category !== cat) return false;
      if (!q) return true;
      return (
        (s.title || "").toLowerCase().includes(q) ||
        (s.command || "").toLowerCase().includes(q) ||
        (s.category || "").toLowerCase().includes(q) ||
        (s.description || "").toLowerCase().includes(q)
      );
    });

    if (!filtered.length) {
      $("snippetsList").innerHTML = `<div class="card"><span style="color:var(--muted);">Сниппетов не найдено</span></div>`;
      return;
    }

    $("snippetsList").innerHTML = filtered
      .map(
        (s) => `
        <div class="card">
          <div class="card-head">
            <strong>${escapeHtml(s.title)}</strong>
            <span class="badge info">${escapeHtml(s.category || "Общее")}</span>
          </div>
          ${s.description ? `<div class="kpi-sub">${escapeHtml(s.description)}</div>` : ""}
          <pre class="snippet-cmd">${escapeHtml(s.command)}</pre>
          <div class="snippet-actions">
            <button class="btn btn-primary btn-sm" data-snip-run="${escapeHtml(s.id)}">▶ Запустить</button>
            <button class="btn btn-sm" data-snip-insert="${escapeHtml(s.id)}">📥 В шелл</button>
            <button class="btn btn-sm" data-snip-edit="${escapeHtml(s.id)}">✏️ Ред.</button>
            <button class="btn btn-danger btn-sm" data-snip-del="${escapeHtml(s.id)}">🗑</button>
          </div>
        </div>`
      )
      .join("");

    $("snippetsList").querySelectorAll("[data-snip-run]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const snip = state.snippets.find((x) => x.id === btn.dataset.snipRun);
        if (!snip) return;
        if (snip.confirm && !confirm(`Запустить команду?\n\n${snip.command}`)) return;
        switchTab("terminal");
        setTermMode("pty");
        runInPty(snip.command);
      });
    });

    $("snippetsList").querySelectorAll("[data-snip-insert]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const snip = state.snippets.find((x) => x.id === btn.dataset.snipInsert);
        if (!snip) return;
        switchTab("terminal");
        setTermMode("runner");
        $("runnerInput").value = snip.command;
        $("runnerInput").focus();
      });
    });

    $("snippetsList").querySelectorAll("[data-snip-edit]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const snip = state.snippets.find((x) => x.id === btn.dataset.snipEdit);
        if (snip) openSnippetModal(snip);
      });
    });

    $("snippetsList").querySelectorAll("[data-snip-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const snip = state.snippets.find((x) => x.id === btn.dataset.snipDel);
        if (!snip || !confirm(`Удалить сниппет "${snip.title}"?`)) return;
        try {
          await apiFetch(`/api/snippets/${encodeURIComponent(snip.id)}`, { method: "DELETE" });
          showToast("Сниппет удалён");
          loadSnippets();
        } catch (err) {
          showToast(`Ошибка: ${err.message}`);
        }
      });
    });
  }

  $("snippetSearch").addEventListener("input", renderSnippets);
  $("snippetCategoryFilter").addEventListener("change", renderSnippets);

  function openSnippetModal(snip = null) {
    state.editingSnippetId = snip ? snip.id : null;
    $("snippetModalTitle").textContent = snip ? "Редактировать сниппет" : "Новый сниппет";
    $("snipTitle").value = snip ? snip.title : "";
    $("snipCategory").value = snip ? snip.category : "Общее";
    $("snipDesc").value = snip ? snip.description || "" : "";
    $("snipCmd").value = snip ? snip.command : "";
    $("snipConfirm").checked = Boolean(snip && snip.confirm);
    $("snippetModal").classList.add("open");
  }

  function closeSnippetModal() {
    $("snippetModal").classList.remove("open");
    state.editingSnippetId = null;
  }

  $("addSnippetBtn").addEventListener("click", () => openSnippetModal(null));
  $("closeSnippetModal").addEventListener("click", closeSnippetModal);
  $("cancelSnippetBtn").addEventListener("click", closeSnippetModal);

  $("saveSnippetBtn").addEventListener("click", async () => {
    const btn = $("saveSnippetBtn");
    if (btn.disabled) return;
    const isEdit = Boolean(state.editingSnippetId);
    const editId = state.editingSnippetId;
    const payload = {
      title: $("snipTitle").value,
      category: $("snipCategory").value,
      description: $("snipDesc").value,
      command: $("snipCmd").value,
      confirm: $("snipConfirm").checked,
    };
    btn.disabled = true;
    try {
      let res;
      if (isEdit) {
        res = await apiFetch(`/api/snippets/${encodeURIComponent(editId)}`, {
          method: "PUT",
          body: JSON.stringify(payload),
        });
        if (res && res.snippet) {
          const idx = state.snippets.findIndex((x) => x.id === editId);
          if (idx >= 0) state.snippets[idx] = res.snippet;
          else state.snippets.unshift(res.snippet);
        }
        showToast("Сниппет обновлён");
      } else {
        res = await apiFetch("/api/snippets", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        if (res && res.snippet) {
          state.snippets.unshift(res.snippet);
          const curCat = $("snippetCategoryFilter").value;
          if (curCat && curCat !== (res.snippet.category || "Общее")) {
            $("snippetCategoryFilter").value = "";
          }
          if ($("snippetSearch").value.trim()) {
            $("snippetSearch").value = "";
          }
        }
        showToast("Сниппет создан");
      }
      closeSnippetModal();
      renderCategoryFilter();
      renderSnippets();
      await loadSnippets();
    } catch (err) {
      showToast(`Ошибка: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });

  // ── File Manager (Dual Panel: Local + Altare U3) ──────────
  const fmState = {
    initialized: false,
    activePanel: 0,
    panels: [
      { fs: "local", path: "/root", parent: "/", entries: [], selected: new Set(), filter: "", sortBy: "name", sortDir: 1, loading: false },
      { fs: "u3", path: "", parent: null, entries: [], selected: new Set(), filter: "", sortBy: "name", sortDir: 1, loading: false },
    ],
    editor: null,
    usage: null,
    infoPath: "",
    map: { fs: "local", path: "/", parent: null },
    backupTimer: null,
    backupLastStatus: null,
    promptCb: null,
    extractTarget: null,
    uploadCancelled: false,
    activeUploadId: null,
  };

  function fmFmtSize(bytes) {
    if (bytes == null || Number.isNaN(Number(bytes))) return "";
    const n = Number(bytes);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} K`;
    if (n < 1024 ** 3) return `${(n / (1024 ** 2)).toFixed(1)} M`;
    return `${(n / (1024 ** 3)).toFixed(2)} G`;
  }

  function fmShortDate(mtime) {
    if (!mtime) return "";
    // "2026-12-21 10:42:52" -> "12-21 10:42"
    return String(mtime).slice(5, 16);
  }

  function fmDisplayPath(fs, path) {
    if (fs === "u3") {
      return `u3:${path || ""}`;
    }
    return path || "/root";
  }

  function fmShortLabel(panel) {
    if (panel.fs === "u3") {
      return `U3 /${(panel.path || "").replace(/^\/+/, "")}`;
    }
    return `Local ${panel.path || "/"}`;
  }

  function fmPanelEl(idx) {
    return document.querySelector(`.fm-pane[data-fm-panel="${idx}"]`);
  }

  function fmActive() {
    return fmState.panels[fmState.activePanel];
  }

  function fmOther() {
    return fmState.panels[fmState.activePanel === 0 ? 1 : 0];
  }

  function fmSelectedEntries(panel) {
    return panel.entries.filter((e) => panel.selected.has(e.path));
  }

  function fmItemIcon(entry) {
    if (entry.type === "dir") return "📁";
    if (entry.is_archive) return "📦";
    if (entry.is_image) return "🖼️";
    if (entry.is_link) return "🔗";
    return "📄";
  }

  function setFmActivePanel(idx) {
    fmState.activePanel = idx === 1 ? 1 : 0;
    [0, 1].forEach((i) => {
      const el = fmPanelEl(i);
      if (el) el.classList.toggle("active", i === fmState.activePanel);
    });
    $("fmPickLeft").classList.toggle("active", fmState.activePanel === 0);
    $("fmPickRight").classList.toggle("active", fmState.activePanel === 1);
    updateFmSwitcherLabels();
  }

  function updateFmSwitcherLabels() {
    $("fmPickLeftText").textContent = fmShortLabel(fmState.panels[0]);
    $("fmPickRightText").textContent = fmShortLabel(fmState.panels[1]);
  }

  function renderFmPanel(idx) {
    const panel = fmState.panels[idx];
    const root = fmPanelEl(idx);
    if (!root) return;

    root.querySelectorAll("[data-fm-fs]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.fmFs === panel.fs);
    });

    const pathInput = root.querySelector('[data-fm-el="path"]');
    if (pathInput && document.activeElement !== pathInput) {
      pathInput.value = panel.fs === "u3" ? `/${panel.path}` : panel.path;
    }

    const listEl = root.querySelector('[data-fm-el="list"]');
    const statusEl = root.querySelector('[data-fm-el="status"]');
    if (panel.loading) {
      listEl.innerHTML = `<div class="fm-empty">Загрузка...</div>`;
      statusEl.textContent = "Загрузка...";
      return;
    }

    const q = (panel.filter || "").trim().toLowerCase();
    let items = panel.entries.filter((e) => !q || e.name.toLowerCase().includes(q));
    items = items.slice().sort((a, b) => {
      if (a.type !== b.type) return a.type === "dir" ? -1 : 1;
      let cmp = 0;
      if (panel.sortBy === "size") cmp = (a.size || 0) - (b.size || 0);
      else if (panel.sortBy === "mtime") cmp = String(a.mtime || "").localeCompare(String(b.mtime || ""));
      else cmp = a.name.toLowerCase().localeCompare(b.name.toLowerCase());
      return cmp * panel.sortDir;
    });

    if (!items.length) {
      listEl.innerHTML = `<div class="fm-empty">${q ? "Ничего не найдено" : "Папка пуста"}</div>`;
    } else {
      listEl.innerHTML = items
        .map((e) => {
          const sel = panel.selected.has(e.path);
          const sizeStr = e.type === "dir" ? (e.count != null ? `${e.count} эл.` : "<DIR>") : fmFmtSize(e.size);
          return `
            <div class="fm-row ${e.type === "dir" ? "is-dir" : ""} ${sel ? "selected" : ""}" data-fm-path="${escapeHtml(e.path)}">
              <input class="fm-row-check" type="checkbox" ${sel ? "checked" : ""} data-fm-chk="1">
              <span class="fm-row-icon">${fmItemIcon(e)}</span>
              <div class="fm-row-main">
                <span class="fm-row-name" title="${escapeHtml(e.name)}">${escapeHtml(e.name)}</span>
              </div>
              <div class="fm-row-meta mono">
                <span>${escapeHtml(sizeStr)}</span>
                <span>${escapeHtml(fmShortDate(e.mtime))}</span>
              </div>
            </div>`;
        })
        .join("");

      listEl.querySelectorAll(".fm-row").forEach((row) => {
        const entryPath = row.dataset.fmPath;
        const entry = panel.entries.find((x) => x.path === entryPath);
        if (!entry) return;
        const chk = row.querySelector('[data-fm-chk="1"]');
        chk.addEventListener("click", (ev) => {
          ev.stopPropagation();
          setFmActivePanel(idx);
          if (chk.checked) panel.selected.add(entry.path);
          else panel.selected.delete(entry.path);
          row.classList.toggle("selected", chk.checked);
          updateFmStatus(idx);
        });
        row.addEventListener("click", () => {
          setFmActivePanel(idx);
          if (entry.type === "dir") {
            panel.selected.clear();
            panel.path = entry.path;
            loadFmPanel(idx);
          } else {
            openFmViewer(panel.fs, entry.path);
          }
        });
      });
    }

    updateFmStatus(idx);
    updateFmSwitcherLabels();
  }

  function updateFmStatus(idx) {
    const panel = fmState.panels[idx];
    const root = fmPanelEl(idx);
    if (!root) return;
    const statusEl = root.querySelector('[data-fm-el="status"]');
    const selCount = panel.selected.size;
    statusEl.innerHTML = `<span>${panel.entries.length} эл.</span><span>${selCount ? `выбрано: ${selCount}` : panel.fs.toUpperCase()}</span>`;
  }

  async function loadFmPanel(idx, force = false) {
    const panel = fmState.panels[idx];
    panel.loading = true;
    renderFmPanel(idx);
    try {
      const qs = new URLSearchParams({
        fs: panel.fs,
        path: panel.path,
        force: force ? "1" : "0",
      });
      const data = await apiFetch(`/api/fm/list?${qs.toString()}`);
      panel.fs = data.fs;
      panel.path = data.path;
      panel.parent = data.parent;
      panel.entries = data.entries || [];
      // Remove selections for vanished entries
      const validPaths = new Set(panel.entries.map((e) => e.path));
      panel.selected.forEach((p) => {
        if (!validPaths.has(p)) panel.selected.delete(p);
      });
    } catch (err) {
      showToast(`Ошибка ${panel.fs.toUpperCase()}: ${err.message}`, 3500);
      panel.entries = [];
    } finally {
      panel.loading = false;
      renderFmPanel(idx);
    }
  }

  function fmFmtGb(bytes) {
    if (bytes == null || Number.isNaN(Number(bytes))) return "--";
    const gb = Number(bytes) / (1024 ** 3);
    if (gb >= 10) return `${gb.toFixed(1)} GB`;
    if (gb >= 0.01) return `${gb.toFixed(2)} GB`;
    return fmFmtSize(bytes);
  }

  function renderFmUsage() {
    const u = fmState.usage;
    if (!u) return;
    const renderOne = (info, textId, barId) => {
      if (!info) return;
      const limit = Math.max(1, Number(info.limit_bytes || 1));
      const limNum = Number(info.limit_gb || limit / (1024 ** 3));
      const limStr = limNum % 1 ? limNum.toFixed(1) : limNum.toFixed(0);
      if (info.used_bytes == null) {
        $(textId).textContent = `... / ${limStr} GB`;
        $(textId).title = "Измерение занятого места...";
        setBar($(barId), 0);
        return;
      }
      const used = Number(info.used_bytes || 0);
      const free = Math.max(0, Number(info.free_bytes ?? (limit - used)));
      const pct = Math.min(100, (used / limit) * 100);
      const usedLabel = fmFmtGb(used);
      const freeLabel = fmFmtGb(free);
      $(textId).textContent = `${usedLabel} / ${limStr} GB`;
      $(textId).title = `Занято: ${usedLabel} (${pct.toFixed(1)}%) · Свободно: ${freeLabel} · Лимит: ${limStr} GB`;
      setBar($(barId), pct);
    };
    renderOne(u.local, "fmUsageLocalText", "fmUsageLocalBar");
    renderOne(u.u3, "fmUsageU3Text", "fmUsageU3Bar");
  }

  async function loadFmUsage(force = false) {
    try {
      const data = await apiFetch(`/api/fm/usage?force=${force ? "1" : "0"}`);
      fmState.usage = data;
      renderFmUsage();
      if ($("diskLimitsModal").classList.contains("open")) {
        updateDiskLimitsSummary();
      }
      if (data.local && data.local.used_bytes == null) {
        setTimeout(() => {
          if (state.activeTab === "fm") loadFmUsage(false);
        }, 3000);
      }
    } catch (_) {}
  }

  function updateDiskLimitsSummary() {
    const u = fmState.usage;
    if (!u) {
      $("diskLimitsSummary").textContent = "";
      return;
    }
    const loc = u.local || {};
    const u3 = u.u3 || {};
    $("diskLimitsSummary").textContent =
      `Local занято: ${fmFmtGb(loc.used_bytes)} · U3 занято: ${fmFmtGb(u3.used_bytes)} (${u3.count ?? 0} объ.)`;
  }

  function openDiskLimitsModal() {
    $("diskLimitLocalInput").value = String(state.diskLimits.local_gb ?? 15);
    $("diskLimitU3Input").value = String(state.diskLimits.u3_gb ?? 10);
    updateDiskLimitsSummary();
    $("diskLimitsModal").classList.add("open");
    loadFmUsage(false);
  }

  function closeDiskLimitsModal() {
    $("diskLimitsModal").classList.remove("open");
  }

  $("closeDiskLimitsModal").addEventListener("click", closeDiskLimitsModal);
  $("diskLimitsCancelBtn").addEventListener("click", closeDiskLimitsModal);
  $("diskLimitsSaveBtn").addEventListener("click", async () => {
    const localGb = Number($("diskLimitLocalInput").value);
    const u3Gb = Number($("diskLimitU3Input").value);
    if (!Number.isFinite(localGb) || !Number.isFinite(u3Gb) || localGb < 0.1 || u3Gb < 0.1) {
      showToast("Укажите положительные числа (минимум 0.1 GB)");
      return;
    }
    try {
      const res = await apiFetch("/api/prefs/disk-limits", {
        method: "PUT",
        body: JSON.stringify({ local_gb: localGb, u3_gb: u3Gb }),
      });
      state.diskLimits = res.diskLimits;
      closeDiskLimitsModal();
      showToast(`Лимиты сохранены: Local ${state.diskLimits.local_gb} GB · U3 ${state.diskLimits.u3_gb} GB`);
      await Promise.all([loadMetrics(), loadFmUsage(true)]);
    } catch (err) {
      showToast(`Ошибка сохранения: ${err.message}`, 3500);
    }
  });

  function ensureFmInitialized() {
    if (fmState.initialized) {
      loadFmUsage(false);
      return;
    }
    fmState.initialized = true;
    setFmActivePanel(0);
    loadFmPanel(0);
    loadFmPanel(1);
    loadFmUsage(false);
  }

  // Panel controls binding
  [0, 1].forEach((idx) => {
    const root = fmPanelEl(idx);
    if (!root) return;
    root.addEventListener("pointerdown", () => {
      if (fmState.activePanel !== idx) setFmActivePanel(idx);
    });
    root.querySelectorAll("[data-fm-fs]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const panel = fmState.panels[idx];
        const nextFs = btn.dataset.fmFs;
        if (panel.fs === nextFs) return;
        panel.fs = nextFs;
        panel.path = nextFs === "u3" ? "" : "/root";
        panel.selected.clear();
        panel.filter = "";
        const fi = root.querySelector('[data-fm-el="filter"]');
        if (fi) fi.value = "";
        setFmActivePanel(idx);
        loadFmPanel(idx, true);
      });
    });
    root.querySelector('[data-fm-act="limits"]').addEventListener("click", openDiskLimitsModal);
    root.querySelector('[data-fm-act="up"]').addEventListener("click", () => {
      const panel = fmState.panels[idx];
      if (panel.parent === null || panel.parent === undefined) return;
      panel.selected.clear();
      panel.path = panel.parent;
      loadFmPanel(idx);
    });
    root.querySelector('[data-fm-act="home"]').addEventListener("click", () => {
      const panel = fmState.panels[idx];
      panel.selected.clear();
      panel.path = panel.fs === "u3" ? "" : "/root";
      loadFmPanel(idx);
    });
    root.querySelector('[data-fm-act="refresh"]').addEventListener("click", () => {
      loadFmPanel(idx, true);
      loadFmUsage(true);
    });
    root.querySelector('[data-fm-act="selall"]').addEventListener("click", () => {
      const panel = fmState.panels[idx];
      if (panel.selected.size >= panel.entries.length && panel.entries.length > 0) {
        panel.selected.clear();
      } else {
        panel.entries.forEach((e) => panel.selected.add(e.path));
      }
      renderFmPanel(idx);
    });
    root.querySelector('[data-fm-form="path"]').addEventListener("submit", (ev) => {
      ev.preventDefault();
      const panel = fmState.panels[idx];
      const val = root.querySelector('[data-fm-el="path"]').value.trim();
      panel.selected.clear();
      if (panel.fs === "u3") {
        panel.path = val.replace(/^u3:/, "").replace(/^\/+/, "");
      } else {
        panel.path = val || "/root";
      }
      loadFmPanel(idx);
    });
    root.querySelector('[data-fm-el="filter"]').addEventListener("input", (ev) => {
      fmState.panels[idx].filter = ev.target.value;
      renderFmPanel(idx);
    });
    root.querySelectorAll("[data-fm-sort]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const panel = fmState.panels[idx];
        const key = btn.dataset.fmSort;
        if (panel.sortBy === key) panel.sortDir *= -1;
        else {
          panel.sortBy = key;
          panel.sortDir = 1;
        }
        renderFmPanel(idx);
      });
    });
  });

  $("fmPickLeft").addEventListener("click", () => setFmActivePanel(0));
  $("fmPickRight").addEventListener("click", () => setFmActivePanel(1));
  $("fmSwapPanelBtn").addEventListener("click", () => setFmActivePanel(fmState.activePanel === 0 ? 1 : 0));

  // Prompt modal helper
  function openFmPrompt({ title, label, value = "", hint = "" }, onOk) {
    fmState.promptCb = onOk;
    $("fmPromptTitle").textContent = title;
    $("fmPromptLabel").textContent = label;
    $("fmPromptInput").value = value;
    $("fmPromptHint").textContent = hint;
    $("fmPromptModal").classList.add("open");
    setTimeout(() => {
      const inp = $("fmPromptInput");
      inp.focus();
      inp.select();
    }, 40);
  }

  function closeFmPrompt() {
    $("fmPromptModal").classList.remove("open");
    fmState.promptCb = null;
  }

  $("closeFmPromptModal").addEventListener("click", closeFmPrompt);
  $("fmPromptCancelBtn").addEventListener("click", closeFmPrompt);
  $("fmPromptOkBtn").addEventListener("click", async () => {
    const val = $("fmPromptInput").value.trim();
    const cb = fmState.promptCb;
    if (!val) {
      showToast("Введите значение");
      return;
    }
    closeFmPrompt();
    if (cb) await cb(val);
  });
  $("fmPromptInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      $("fmPromptOkBtn").click();
    }
  });

  // Chunked upload helper (fits nginx 128k client_max_body_size)
  async function fmUploadRawBlob({ fs, dir, name, blob, onProgress, isCancelled }) {
    const init = await apiFetch("/api/fm/upload/init", {
      method: "POST",
      body: JSON.stringify({ fs, path: dir, name, size: blob.size }),
    });
    const uploadId = init.upload_id;
    const chunkSize = init.chunk_size || 98304;
    fmState.activeUploadId = uploadId;
    try {
      let offset = 0;
      let index = 0;
      while (offset < blob.size || (blob.size === 0 && index === 0)) {
        if (isCancelled && isCancelled()) {
          throw new Error("Загрузка отменена");
        }
        const slice = blob.slice(offset, offset + chunkSize);
        const headers = { "Content-Type": "application/octet-stream" };
        if (state.initData) headers["X-Telegram-Init-Data"] = state.initData;
        if (state.sessionToken) headers["X-Panel-Session"] = state.sessionToken;

        let ok = false;
        let lastErr = null;
        for (let attempt = 0; attempt < 4; attempt += 1) {
          const resp = await fetch(
            apiUrl(`/api/fm/upload/chunk?id=${encodeURIComponent(uploadId)}&index=${index}`),
            { method: "POST", headers, body: slice }
          );
          if (resp.status === 429) {
            await new Promise((r) => setTimeout(r, 350 * (attempt + 1)));
            continue;
          }
          if (!resp.ok) {
            const errData = await resp.json().catch(() => ({}));
            lastErr = new Error(errData.error || `HTTP ${resp.status}`);
            break;
          }
          ok = true;
          break;
        }
        if (!ok) throw lastErr || new Error("Ошибка загрузки чанка");
        offset += slice.size;
        index += 1;
        if (onProgress) onProgress(offset, blob.size);
        if (blob.size === 0) break;
      }
      return await apiFetch("/api/fm/upload/finish", {
        method: "POST",
        body: JSON.stringify({ upload_id: uploadId }),
      });
    } catch (err) {
      await apiFetch("/api/fm/upload/abort", {
        method: "POST",
        body: JSON.stringify({ upload_id: uploadId }),
      }).catch(() => {});
      throw err;
    } finally {
      if (fmState.activeUploadId === uploadId) fmState.activeUploadId = null;
    }
  }

  // Viewer / Editor Modal
  async function openFmViewer(fs, path) {
    try {
      const data = await apiFetch(`/api/fm/read?fs=${encodeURIComponent(fs)}&path=${encodeURIComponent(path)}`);
      fmState.editor = {
        fs: data.fs,
        path: data.path,
        name: data.name,
        editable: Boolean(data.editable),
        isArchive: data.mode === "archive",
      };
      $("fmEditorTitle").textContent = data.name || path;
      $("fmEditorMeta").textContent = `${fmDisplayPath(data.fs, data.path)} · ${fmFmtSize(data.size)}`;
      $("fmEditorNote").style.display = "none";
      $("fmEditorText").style.display = "none";
      $("fmEditorImageWrap").style.display = "none";
      $("fmEditorArchiveWrap").style.display = "none";
      $("fmEditorBinary").style.display = "none";
      $("fmEditorSaveBtn").style.display = "none";
      $("fmEditorExtractHereBtn").style.display = "none";
      $("fmEditorExtractOtherBtn").style.display = "none";
      $("fmEditorStats").textContent = "";

      if (data.message || data.error) {
        $("fmEditorNote").textContent = data.message || data.error;
        $("fmEditorNote").style.display = "block";
      }

      if (data.mode === "text") {
        const ta = $("fmEditorText");
        ta.value = data.content || "";
        ta.readOnly = !data.editable;
        ta.style.display = "block";
        $("fmEditorSaveBtn").style.display = data.editable ? "inline-flex" : "none";
        const lines = (data.content || "").split("\n").length;
        $("fmEditorStats").textContent = `${lines} строк · ${data.editable ? "редактируемый" : "только чтение"}`;
      } else if (data.mode === "image") {
        $("fmEditorImage").src = data.data_url;
        $("fmEditorImageWrap").style.display = "flex";
        $("fmEditorStats").textContent = data.mime || "image";
      } else if (data.mode === "archive") {
        const entries = data.entries || [];
        $("fmEditorArchiveList").innerHTML = entries.length
          ? entries
              .map(
                (item) => `<div class="fm-archive-entry"><span>${item.is_dir ? "📁" : "📄"} ${escapeHtml(item.name)}</span><span>${item.is_dir ? "" : fmFmtSize(item.size)}</span></div>`
              )
              .join("")
          : `<div class="fm-empty">Архив пуст</div>`;
        $("fmEditorArchiveWrap").style.display = "block";
        $("fmEditorExtractHereBtn").style.display = "inline-flex";
        $("fmEditorExtractOtherBtn").style.display = "inline-flex";
        $("fmEditorStats").textContent = `Элементов: ${data.total_count}${data.truncated ? " (показаны первые 500)" : ""} · ${fmFmtSize(data.total_size)}`;
      } else {
        $("fmEditorBinary").textContent = data.message || data.error || "Бинарный файл. Используйте кнопку ↓ для скачивания.";
        $("fmEditorBinary").style.display = "block";
      }

      $("fmEditorModal").classList.add("open");
    } catch (err) {
      showToast(`Не удалось открыть: ${err.message}`, 3500);
    }
  }

  function closeFmEditor() {
    $("fmEditorModal").classList.remove("open");
    $("fmEditorImage").removeAttribute("src");
    fmState.editor = null;
  }

  $("closeFmEditorModal").addEventListener("click", closeFmEditor);
  $("fmEditorCloseBtn").addEventListener("click", closeFmEditor);

  $("fmEditorCopyPathBtn").addEventListener("click", async () => {
    if (!fmState.editor) return;
    const p = fmDisplayPath(fmState.editor.fs, fmState.editor.path);
    const ok = await copyToClipboard(p);
    showToast(ok ? `Скопировано: ${p}` : "Не удалось скопировать");
  });

  $("fmEditorDownloadBtn").addEventListener("click", async () => {
    if (!fmState.editor) return;
    try {
      const data = await apiFetch("/api/fm/download-token", {
        method: "POST",
        body: JSON.stringify({ fs: fmState.editor.fs, path: fmState.editor.path }),
      });
      const url = `${location.origin}${apiUrl(`/api/fm/download?token=${encodeURIComponent(data.token)}`)}`;
      if (tg && typeof tg.openLink === "function") {
        tg.openLink(url);
      } else {
        window.open(url, "_blank");
      }
    } catch (err) {
      showToast(`Ошибка скачивания: ${err.message}`);
    }
  });

  $("fmEditorSaveBtn").addEventListener("click", async () => {
    if (!fmState.editor || !fmState.editor.editable) return;
    const content = $("fmEditorText").value;
    const { fs, path, name } = fmState.editor;
    try {
      const encoded = new TextEncoder().encode(content);
      if (encoded.byteLength <= 80 * 1024) {
        await apiFetch("/api/fm/write", {
          method: "POST",
          body: JSON.stringify({ fs, path, content }),
        });
      } else {
        const parentDir = fs === "u3"
          ? (path.includes("/") ? path.slice(0, path.lastIndexOf("/") + 1) : "")
          : (path.includes("/") ? path.slice(0, path.lastIndexOf("/")) || "/" : "/");
        await fmUploadRawBlob({
          fs,
          dir: parentDir,
          name,
          blob: new Blob([encoded], { type: "text/plain;charset=utf-8" }),
        });
      }
      showToast("Файл сохранён");
      $("fmEditorMeta").textContent = `${fmDisplayPath(fs, path)} · ${fmFmtSize(encoded.byteLength)}`;
      loadFmPanel(fmState.activePanel, true);
      loadFmUsage(true);
    } catch (err) {
      showToast(`Ошибка сохранения: ${err.message}`, 3500);
    }
  });

  async function runFmExtract(srcFs, srcPath, dstIdx) {
    const dstPanel = fmState.panels[dstIdx];
    showToast("Распаковка...");
    try {
      const res = await apiFetch("/api/fm/archive/extract", {
        method: "POST",
        body: JSON.stringify({
          src_fs: srcFs,
          src_path: srcPath,
          dst_fs: dstPanel.fs,
          dst_dir: dstPanel.path,
        }),
      });
      showToast(`Распаковано: ${res.extracted} эл.`);
      await loadFmPanel(dstIdx, true);
      loadFmUsage(true);
    } catch (err) {
      showToast(`Ошибка распаковки: ${err.message}`, 4000);
    }
  }

  $("fmEditorExtractHereBtn").addEventListener("click", async () => {
    if (!fmState.editor) return;
    const { fs, path } = fmState.editor;
    closeFmEditor();
    await runFmExtract(fs, path, fmState.activePanel);
  });

  $("fmEditorExtractOtherBtn").addEventListener("click", async () => {
    if (!fmState.editor) return;
    const { fs, path } = fmState.editor;
    closeFmEditor();
    await runFmExtract(fs, path, fmState.activePanel === 0 ? 1 : 0);
  });

  // Action bar handlers
  async function fmTransferAction(mode) {
    const src = fmActive();
    const dst = fmOther();
    const selected = fmSelectedEntries(src);
    if (!selected.length) {
      showToast("Сначала отметьте файлы/папки галочкой");
      return;
    }
    const label = mode === "move" ? "Переместить" : "Скопировать";
    const targetDesc = fmDisplayPath(dst.fs, dst.path);
    if (mode === "move" && !confirm(`${label} ${selected.length} эл. в ${targetDesc}?`)) return;
    showToast(`${label}: ${selected.length} эл. ...`);
    try {
      await apiFetch("/api/fm/transfer", {
        method: "POST",
        body: JSON.stringify({
          src_fs: src.fs,
          src_paths: selected.map((e) => e.path),
          dst_fs: dst.fs,
          dst_dir: dst.path,
          mode,
        }),
      });
      src.selected.clear();
      showToast(mode === "move" ? "Перемещено" : "Скопировано");
      await Promise.all([loadFmPanel(0, true), loadFmPanel(1, true)]);
      loadFmUsage(true);
    } catch (err) {
      showToast(`Ошибка: ${err.message}`, 4000);
    }
  }

  $("fmBtnCopy").addEventListener("click", () => fmTransferAction("copy"));
  $("fmBtnMove").addEventListener("click", () => fmTransferAction("move"));

  $("fmBtnRename").addEventListener("click", () => {
    const panel = fmActive();
    const selected = fmSelectedEntries(panel);
    if (selected.length !== 1) {
      showToast("Выберите ровно один элемент для переименования");
      return;
    }
    const item = selected[0];
    openFmPrompt(
      {
        title: "Переименовать",
        label: "Новое имя",
        value: item.name,
        hint: fmDisplayPath(panel.fs, item.path),
      },
      async (newName) => {
        try {
          await apiFetch("/api/fm/rename", {
            method: "POST",
            body: JSON.stringify({ fs: panel.fs, path: item.path, new_name: newName }),
          });
          panel.selected.clear();
          showToast("Переименовано");
          await loadFmPanel(fmState.activePanel, true);
        } catch (err) {
          showToast(`Ошибка: ${err.message}`, 3500);
        }
      }
    );
  });

  $("fmBtnDelete").addEventListener("click", async () => {
    const panel = fmActive();
    const selected = fmSelectedEntries(panel);
    if (!selected.length) {
      showToast("Отметьте элементы для удаления");
      return;
    }
    const names = selected.slice(0, 5).map((e) => e.name).join(", ");
    const suffix = selected.length > 5 ? ` и ещё ${selected.length - 5}` : "";
    if (!confirm(`Удалить (${selected.length}): ${names}${suffix}?`)) return;
    try {
      await apiFetch("/api/fm/delete", {
        method: "POST",
        body: JSON.stringify({ fs: panel.fs, paths: selected.map((e) => e.path) }),
      });
      panel.selected.clear();
      showToast("Удалено");
      await loadFmPanel(fmState.activePanel, true);
      loadFmUsage(true);
    } catch (err) {
      showToast(`Ошибка удаления: ${err.message}`, 3500);
    }
  });

  $("fmBtnMkdir").addEventListener("click", () => {
    const panel = fmActive();
    openFmPrompt(
      {
        title: "Новая папка",
        label: "Имя папки",
        hint: `В: ${fmDisplayPath(panel.fs, panel.path)}`,
      },
      async (name) => {
        try {
          await apiFetch("/api/fm/mkdir", {
            method: "POST",
            body: JSON.stringify({ fs: panel.fs, path: panel.path, name }),
          });
          showToast("Папка создана");
          await loadFmPanel(fmState.activePanel, true);
        } catch (err) {
          showToast(`Ошибка: ${err.message}`, 3500);
        }
      }
    );
  });

  $("fmBtnTouch").addEventListener("click", () => {
    const panel = fmActive();
    openFmPrompt(
      {
        title: "Новый файл",
        label: "Имя файла",
        hint: `В: ${fmDisplayPath(panel.fs, panel.path)}`,
      },
      async (name) => {
        try {
          const res = await apiFetch("/api/fm/touch", {
            method: "POST",
            body: JSON.stringify({ fs: panel.fs, path: panel.path, name, content: "" }),
          });
          showToast("Файл создан");
          await loadFmPanel(fmState.activePanel, true);
          openFmViewer(panel.fs, res.path);
        } catch (err) {
          showToast(`Ошибка: ${err.message}`, 3500);
        }
      }
    );
  });

  // Disk Usage Map modal (treemap + heaviest nested folders)
  const FM_MAP_COLORS = [
    "linear-gradient(135deg, #0284c7, #0369a1)",
    "linear-gradient(135deg, #0d9488, #0f766e)",
    "linear-gradient(135deg, #4f46e5, #4338ca)",
    "linear-gradient(135deg, #7c3aed, #6d28d9)",
    "linear-gradient(135deg, #d97706, #b45309)",
    "linear-gradient(135deg, #e11d48, #be123c)",
    "linear-gradient(135deg, #059669, #047857)",
    "linear-gradient(135deg, #2563eb, #1d4ed8)",
  ];

  function fmLayoutTreemap(items, x, y, w, h) {
    const valid = items.filter((it) => it.size > 0);
    if (!valid.length || w <= 0 || h <= 0) return [];
    if (valid.length === 1) {
      return [{ ...valid[0], x, y, w, h }];
    }
    const total = valid.reduce((acc, it) => acc + it.size, 0);
    // Split into two balanced halves (recursive slice-and-dice by aspect ratio)
    let halfSum = 0;
    let splitIdx = 1;
    for (let i = 0; i < valid.length - 1; i += 1) {
      halfSum += valid[i].size;
      splitIdx = i + 1;
      if (halfSum >= total * 0.5) break;
    }
    const groupA = valid.slice(0, splitIdx);
    const groupB = valid.slice(splitIdx);
    const sumA = groupA.reduce((acc, it) => acc + it.size, 0);
    const ratio = sumA / Math.max(1, total);

    if (w >= h) {
      const wA = w * ratio;
      return [
        ...fmLayoutTreemap(groupA, x, y, wA, h),
        ...fmLayoutTreemap(groupB, x + wA, y, w - wA, h),
      ];
    }
    const hA = h * ratio;
    return [
      ...fmLayoutTreemap(groupA, x, y, w, hA),
      ...fmLayoutTreemap(groupB, x, y + hA, w, h - hA),
    ];
  }

  function jumpFmToFolder(fs, path) {
    const idx = fmState.activePanel;
    const panel = fmState.panels[idx];
    panel.fs = fs;
    panel.path = fs === "u3" ? String(path || "").replace(/^u3:/, "").replace(/^\/+/, "") : (path || "/");
    panel.selected.clear();
    panel.filter = "";
    const root = fmPanelEl(idx);
    if (root) {
      const fi = root.querySelector('[data-fm-el="filter"]');
      if (fi) fi.value = "";
    }
    closeFmDiskMapModal();
    loadFmPanel(idx, false);
    showToast(`Открыто: ${fmDisplayPath(panel.fs, panel.path)}`);
  }

  async function loadFmDiskMap(force = false) {
    const fs = fmState.map.fs;
    const path = fmState.map.path;
    $("fmMapFsLocal").classList.toggle("active", fs === "local");
    $("fmMapFsU3").classList.toggle("active", fs === "u3");
    $("fmMapSummary").textContent = `Сканирование ${fmDisplayPath(fs, path)}...`;
    $("fmMapTreemap").innerHTML = `<div class="fm-empty" style="padding-top:76px;">Построение карты...</div>`;
    $("fmMapList").innerHTML = "";

    try {
      const qs = new URLSearchParams({ fs, path, top: "40", force: force ? "1" : "0" });
      const data = await apiFetch(`/api/fm/disk-map?${qs.toString()}`);
      fmState.map.fs = data.fs;
      fmState.map.path = data.path;
      fmState.map.parent = data.parent;
      $("fmMapUpBtn").disabled = data.parent === null || data.parent === undefined;

      const total = Number(data.total_bytes || 0);
      $("fmMapSummary").textContent =
        `${fmDisplayPath(data.fs, data.path)} · ${fmFmtGb(total)} · файлов: ${data.files_count} · папок: ${data.dirs_count}${data.truncated ? " (лимит 150k)" : ""}`;

      // Render treemap
      const mapEl = $("fmMapTreemap");
      const children = data.children || [];
      if (!children.length || total <= 0) {
        mapEl.innerHTML = `<div class="fm-empty" style="padding-top:76px;">Пусто</div>`;
      } else {
        // Group tiny tail into "Остальное" if > 14 items
        let plotItems = children;
        if (children.length > 14) {
          const head = children.slice(0, 13);
          const tail = children.slice(13);
          const tailSize = tail.reduce((a, b) => a + b.size, 0);
          plotItems = [
            ...head,
            { name: `Остальное (${tail.length})`, path: data.path, size: tailSize, files_count: 0, is_dir: false },
          ];
        }
        const W = mapEl.clientWidth || 640;
        const H = mapEl.clientHeight || 220;
        const rects = fmLayoutTreemap(plotItems, 0, 0, W, H);
        mapEl.innerHTML = rects
          .map((r, i) => {
            const pct = ((r.size / Math.max(1, total)) * 100).toFixed(1);
            const showName = r.w >= 44 && r.h >= 22;
            const showSize = r.w >= 54 && r.h >= 38;
            const bg = r.is_dir ? FM_MAP_COLORS[i % FM_MAP_COLORS.length] : "linear-gradient(135deg, #475569, #334155)";
            return `<button class="fm-treemap-tile" type="button" data-map-jump="${escapeHtml(r.path)}"
              style="left:${(r.x / W * 100).toFixed(2)}%;top:${(r.y / H * 100).toFixed(2)}%;width:${(r.w / W * 100).toFixed(2)}%;height:${(r.h / H * 100).toFixed(2)}%;background:${bg};"
              title="${escapeHtml(r.name)} — ${fmFmtGb(r.size)} (${pct}%)">
              ${showName ? `<span class="fm-treemap-name">${escapeHtml(r.name)}</span>` : ""}
              ${showSize ? `<span class="fm-treemap-size">${fmFmtGb(r.size)} · ${pct}%</span>` : ""}
            </button>`;
          })
          .join("");

        mapEl.querySelectorAll("[data-map-jump]").forEach((btn) => {
          btn.addEventListener("click", () => {
            jumpFmToFolder(data.fs, btn.dataset.mapJump);
          });
        });
      }

      // Render nested heaviest list
      const heaviest = data.heaviest || [];
      const listEl = $("fmMapList");
      if (!heaviest.length) {
        listEl.innerHTML = `<div class="fm-empty">Вложенных папок нет</div>`;
      } else {
        listEl.innerHTML = heaviest
          .map(
            (h) => `
            <div class="fm-map-row">
              <div class="fm-map-row-main" data-map-open="${escapeHtml(h.path)}" title="Открыть в Файлах: ${escapeHtml(h.path)}">
                <div class="fm-map-row-top">
                  <span class="fm-map-row-path mono">📁 ${escapeHtml(h.rel || h.name)}</span>
                  <span class="fm-map-row-meta mono">${fmFmtGb(h.size)} · ${Number(h.pct).toFixed(1)}% · ${h.files_count} ф.</span>
                </div>
                <div class="fm-map-row-bar"><div style="width:${Math.max(1, Math.min(100, h.pct))}%;"></div></div>
              </div>
              <button class="btn btn-sm" type="button" data-map-drill="${escapeHtml(h.path)}" title="Карта этой папки" style="padding:4px 7px;">▸</button>
            </div>`
          )
          .join("");

        listEl.querySelectorAll("[data-map-open]").forEach((el) => {
          el.addEventListener("click", () => jumpFmToFolder(data.fs, el.dataset.mapOpen));
        });
        listEl.querySelectorAll("[data-map-drill]").forEach((btn) => {
          btn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            fmState.map.path = btn.dataset.mapDrill;
            loadFmDiskMap(false);
          });
        });
      }
    } catch (err) {
      $("fmMapSummary").textContent = `Ошибка: ${err.message}`;
      $("fmMapTreemap").innerHTML = `<div class="fm-empty" style="color:var(--danger);padding-top:76px;">${escapeHtml(err.message)}</div>`;
    }
  }

  function closeFmDiskMapModal() {
    $("fmDiskMapModal").classList.remove("open");
  }

  $("fmBtnDiskMap").addEventListener("click", () => {
    const active = fmActive();
    fmState.map.fs = active.fs;
    fmState.map.path = active.fs === "local" ? (active.path || "/") : (active.path || "");
    $("fmDiskMapModal").classList.add("open");
    loadFmDiskMap(false);
  });
  $("closeFmDiskMapModal").addEventListener("click", closeFmDiskMapModal);
  $("fmDiskMapCloseBtn").addEventListener("click", closeFmDiskMapModal);
  $("fmMapFsLocal").addEventListener("click", () => {
    fmState.map.fs = "local";
    fmState.map.path = "/";
    loadFmDiskMap(false);
  });
  $("fmMapFsU3").addEventListener("click", () => {
    fmState.map.fs = "u3";
    fmState.map.path = "";
    loadFmDiskMap(false);
  });
  $("fmMapRootBtn").addEventListener("click", () => {
    fmState.map.path = fmState.map.fs === "local" ? "/" : "";
    loadFmDiskMap(false);
  });
  $("fmMapUpBtn").addEventListener("click", () => {
    if (fmState.map.parent === null || fmState.map.parent === undefined) return;
    fmState.map.path = fmState.map.parent;
    loadFmDiskMap(false);
  });
  $("fmMapCurBtn").addEventListener("click", () => {
    const active = fmActive();
    fmState.map.fs = active.fs;
    fmState.map.path = active.path || (active.fs === "local" ? "/" : "");
    loadFmDiskMap(false);
  });
  $("fmMapRefreshBtn").addEventListener("click", () => loadFmDiskMap(true));

  // Server Backup to U3 modal (u3backup)
  function stopFmBackupPolling() {
    if (fmState.backupTimer) {
      clearInterval(fmState.backupTimer);
      fmState.backupTimer = null;
    }
  }

  function fmtEtaShort(sec) {
    if (sec == null || Number.isNaN(Number(sec)) || Number(sec) < 0) return "--";
    const s = Math.floor(Number(sec));
    if (s < 60) return `${s}с`;
    if (s < 3600) return `${Math.floor(s / 60)}м ${String(s % 60).padStart(2, "0")}с`;
    return `${Math.floor(s / 3600)}ч ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}м`;
  }

  function renderFmBackupStatus(st) {
    const box = $("fmBackupProgressBox");
    if (!st || st.status === "idle") {
      box.style.display = "none";
      $("fmBackupCreateBtn").disabled = false;
      return;
    }
    box.style.display = "block";
    const running = st.status === "running";
    const pct = Math.max(0, Math.min(100, Number(st.percent || 0)));
    $("fmBackupStage").textContent = st.stage || st.status;
    $("fmBackupPct").textContent = `${pct.toFixed(1)}%`;
    const bar = $("fmBackupBar");
    bar.style.width = `${pct}%`;
    bar.classList.remove("warn", "danger");
    if (st.status === "failed" || st.status === "cancelled") bar.classList.add("danger");

    const doneStr = fmFmtGb(st.compressed_bytes || 0);
    const estStr = st.estimated_bytes ? fmFmtGb(st.estimated_bytes) : "--";
    const parts = [];
    if (st.action === "restore") parts.push("Восстановление");
    parts.push(`${doneStr} / ${estStr}`);
    if (st.speed_bps) parts.push(`${fmFmtSize(st.speed_bps)}/с`);
    if (running && st.eta_sec != null) parts.push(`ETA ${fmtEtaShort(st.eta_sec)}`);
    if (st.parts_done) parts.push(st.parts_total ? `часть ${st.parts_done}/${st.parts_total}` : `часть ${st.parts_done}`);
    if (st.error) parts.push(`Ошибка: ${st.error}`);
    $("fmBackupMeta").textContent = parts.join(" · ");

    $("fmBackupCancelBtn").style.display = running ? "inline-flex" : "none";
    $("fmBackupCreateBtn").disabled = running;
  }

  async function pollFmBackupStatus() {
    try {
      const st = await apiFetch("/api/fm/backup/status");
      const prev = fmState.backupLastStatus;
      fmState.backupLastStatus = st.status;
      renderFmBackupStatus(st);
      if (st.status === "running") {
        if (!fmState.backupTimer && $("fmBackupModal").classList.contains("open")) {
          fmState.backupTimer = setInterval(pollFmBackupStatus, 1500);
        }
      } else {
        stopFmBackupPolling();
        if (prev === "running") {
          if (st.status === "done") {
            showToast(st.action === "restore" ? "Восстановление завершено!" : "Бекап успешно создан на U3!", 4000);
          } else if (st.status === "failed") {
            showToast(`Ошибка: ${st.error || "см. статус"}`, 4500);
          } else if (st.status === "cancelled") {
            showToast("Операция отменена");
          }
          loadFmBackupList();
          loadFmUsage(true);
          loadFmPanel(0, true);
          loadFmPanel(1, true);
        }
      }
    } catch (_) {}
  }

  async function loadFmBackupList() {
    const listEl = $("fmBackupList");
    listEl.innerHTML = `<div class="fm-empty">Загрузка списка...</div>`;
    try {
      const data = await apiFetch("/api/fm/backup/list");
      const backups = data.backups || [];
      if (!backups.length) {
        listEl.innerHTML = `<div class="fm-empty">Бекапов на U3 пока нет</div>`;
        return;
      }
      listEl.innerHTML = backups
        .map((b) => {
          const ok = b.status !== "broken";
          const dt = (b.created_at || "").replace("T", " ").replace("+00:00", " UTC");
          const encBadge = b.encryption === "gpg-aes256"
            ? `<span class="badge ok" title="Зашифрован GPG AES-256 + HMAC">AES-256</span>`
            : `<span class="badge" title="Без шифрования">plain</span>`;
          return `
            <div class="fm-backup-item">
              <div class="fm-backup-item-head">
                <span class="mono" style="font-weight:700;font-size:12px;word-break:break-all;">${escapeHtml(b.id)}</span>
                <div style="display:flex;gap:4px;flex-wrap:wrap;">
                  ${ok ? encBadge : ""}
                  <span class="badge ${ok ? "info" : "err"}">${escapeHtml(ok ? (b.profile || "backup") : "повреждён")}</span>
                </div>
              </div>
              <div class="kpi-sub mono" style="font-size:11px;">
                ${ok ? `${fmFmtGb(b.compressed_bytes)} / ${fmFmtGb(b.raw_bytes)} · частей: ${b.parts_count || 0} · ${escapeHtml(dt)}` : escapeHtml(b.error || "")}
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap;">
                ${ok ? `<button class="btn btn-primary btn-sm" data-bk-restore="${escapeHtml(b.id)}" type="button">Восст.</button>` : ""}
                <button class="btn btn-danger btn-sm" data-bk-del="${escapeHtml(b.id)}" type="button">Удалить</button>
              </div>
            </div>`;
        })
        .join("");

      listEl.querySelectorAll("[data-bk-restore]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const bid = btn.dataset.bkRestore;
          openFmPrompt(
            {
              title: `Восстановить ${bid}`,
              label: "Целевая папка (абсолютный путь, кроме '/')",
              value: `/root/restore-${bid}`,
              hint: "Восстановление поверх '/' доступно только из CLI: u3backup restore <id> --target / --yes",
            },
            async (target) => {
              if (target.trim() === "/") {
                showToast("Восстановление в '/' запрещено из веб-панели — используйте CLI", 4500);
                return;
              }
              try {
                await apiFetch("/api/fm/backup/restore", {
                  method: "POST",
                  body: JSON.stringify({ backup_id: bid, target }),
                });
                showToast("Восстановление запущено...");
                fmState.backupLastStatus = "running";
                pollFmBackupStatus();
              } catch (err) {
                showToast(`Ошибка: ${err.message}`, 4000);
              }
            }
          );
        });
      });

      listEl.querySelectorAll("[data-bk-del]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const bid = btn.dataset.bkDel;
          if (!confirm(`Удалить бекап ${bid} с U3?`)) return;
          try {
            await apiFetch("/api/fm/backup/delete", {
              method: "POST",
              body: JSON.stringify({ backup_id: bid }),
            });
            showToast(`Бекап ${bid} удалён`);
            loadFmBackupList();
            loadFmUsage(true);
            loadFmPanel(0, true);
            loadFmPanel(1, true);
          } catch (err) {
            showToast(`Ошибка удаления: ${err.message}`, 3500);
          }
        });
      });
    } catch (err) {
      listEl.innerHTML = `<div class="fm-empty" style="color:var(--danger);">Ошибка: ${escapeHtml(err.message)}</div>`;
    }
  }

  function closeFmBackupModal() {
    $("fmBackupModal").classList.remove("open");
    stopFmBackupPolling();
  }

  $("fmBtnBackup").addEventListener("click", () => {
    $("fmBackupEstimateBox").style.display = "none";
    $("fmBackupModal").classList.add("open");
    pollFmBackupStatus();
    loadFmBackupList();
  });
  $("closeFmBackupModal").addEventListener("click", closeFmBackupModal);
  $("fmBackupCloseBtn").addEventListener("click", closeFmBackupModal);
  $("fmBackupRefreshBtn").addEventListener("click", loadFmBackupList);

  $("fmBackupEstimateBtn").addEventListener("click", async () => {
    const profile = $("fmBackupProfile").value;
    const box = $("fmBackupEstimateBox");
    box.style.display = "block";
    box.textContent = "Подсчёт файлов и оценка сжатия...";
    try {
      const est = await apiFetch(`/api/fm/backup/estimate?profile=${encodeURIComponent(profile)}`);
      const fitBadge = est.fits === true
        ? `<span class="badge ok">Поместится</span>`
        : (est.fits === false ? `<span class="badge err">Не хватит места</span>` : "");
      box.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:4px;">
          <strong>Оценка (${escapeHtml(est.profile)} · ${escapeHtml(est.encryption || "none")})</strong>${fitBadge}
        </div>
        <div class="mono" style="font-size:11.5px;color:var(--muted);line-height:1.5;">
          Файлов: ${est.files_count} · Папок: ${est.dirs_count}<br>
          Исходно: ${fmFmtGb(est.raw_bytes)} · Архив gz: ~${fmFmtGb(est.estimated_compressed_bytes)}<br>
          U3 свободно: ${est.u3_free_bytes != null ? fmFmtGb(est.u3_free_bytes) : "--"} из ${est.u3_limit_gb} GB
        </div>`;
    } catch (err) {
      box.textContent = `Ошибка оценки: ${err.message}`;
    }
  });

  $("fmBackupCreateBtn").addEventListener("click", async () => {
    const profile = $("fmBackupProfile").value;
    const level = Number($("fmBackupLevel").value || 3);
    const keep = Math.max(0, Number($("fmBackupKeep").value || 0));
    const keepNote = keep > 0 ? `, хранить: ${keep}` : "";
    if (!confirm(`Запустить зашифрованный бекап (${profile}, gzip-${level}${keepNote}) на U3?`)) return;
    try {
      await apiFetch("/api/fm/backup/create", {
        method: "POST",
        body: JSON.stringify({ profile, level, keep }),
      });
      showToast("Бекап запущен...");
      fmState.backupLastStatus = "running";
      pollFmBackupStatus();
    } catch (err) {
      showToast(`Ошибка запуска: ${err.message}`, 4000);
    }
  });

  $("fmBackupPruneBtn").addEventListener("click", async () => {
    const keep = Number($("fmBackupKeep").value || 0);
    const profile = $("fmBackupProfile").value;
    if (!Number.isInteger(keep) || keep < 1) {
      showToast("Укажите 'Хранить копий' >= 1");
      return;
    }
    if (!confirm(`Удалить старые бекапы профиля '${profile}', оставив ${keep} последних?`)) return;
    try {
      const res = await apiFetch("/api/fm/backup/prune", {
        method: "POST",
        body: JSON.stringify({ keep, profile }),
      });
      const n = (res.removed || []).length;
      showToast(n ? `Удалено старых бекапов: ${n}` : "Удалять нечего");
      loadFmBackupList();
      loadFmUsage(true);
      loadFmPanel(0, true);
      loadFmPanel(1, true);
    } catch (err) {
      showToast(`Ошибка ротации: ${err.message}`, 3500);
    }
  });

  $("fmBackupCancelBtn").addEventListener("click", async () => {
    if (!confirm("Остановить текущую операцию?")) return;
    try {
      await apiFetch("/api/fm/backup/cancel", { method: "POST" });
      showToast("Отмена отправлена...");
    } catch (err) {
      showToast(`Ошибка: ${err.message}`);
    }
  });

  // Info modal
  function closeFmInfoModal() {
    $("fmInfoModal").classList.remove("open");
  }
  $("closeFmInfoModal").addEventListener("click", closeFmInfoModal);
  $("fmInfoCloseBtn").addEventListener("click", closeFmInfoModal);
  $("fmInfoCopyPathBtn").addEventListener("click", async () => {
    if (!fmState.infoPath) return;
    const ok = await copyToClipboard(fmState.infoPath);
    showToast(ok ? `Скопировано: ${fmState.infoPath}` : "Не удалось скопировать");
  });

  $("fmBtnInfo").addEventListener("click", async () => {
    const panel = fmActive();
    const selected = fmSelectedEntries(panel);
    if (selected.length > 1) {
      showToast("Выберите один элемент (или снимите выбор для инфо о текущей папке)");
      return;
    }
    const targetPath = selected.length === 1 ? selected[0].path : panel.path;
    fmState.infoPath = fmDisplayPath(panel.fs, targetPath);
    $("fmInfoTitle").textContent = selected.length === 1 ? selected[0].name : (targetPath || "/");
    $("fmInfoBody").innerHTML = `<div class="fm-empty">Загрузка информации...</div>`;
    $("fmInfoModal").classList.add("open");

    try {
      const qs = new URLSearchParams({ fs: panel.fs, path: targetPath });
      const info = await apiFetch(`/api/fm/info?${qs.toString()}`);
      const typeMap = { dir: "Папка", file: "Файл", symlink: "Симлинк", other: "Другое" };
      const rows = [
        ["Хранилище", info.fs === "u3" ? "Altare U3" : "Локальный диск"],
        ["Тип", typeMap[info.type] || info.type],
        ["Имя", info.name],
        ["Путь", fmDisplayPath(info.fs, info.path)],
      ];
      if (info.link_target) rows.push(["Цель ссылки", info.link_target]);
      if (info.size != null) {
        const sizeLine = `${fmFmtSize(info.size)} (${Number(info.size).toLocaleString("ru-RU")} B)`;
        rows.push([info.type === "dir" ? "Размер файлов" : "Размер", sizeLine]);
      }
      if (info.disk_usage_bytes != null && info.disk_usage_bytes !== info.size) {
        rows.push(["На диске", `${fmFmtSize(info.disk_usage_bytes)} (${Number(info.disk_usage_bytes).toLocaleString("ru-RU")} B)`]);
      }
      if (info.type === "dir") {
        rows.push(["Файлов", `${info.files_count ?? 0}${info.truncated ? "+" : ""}`]);
        rows.push(["Подпапок", `${info.dirs_count ?? 0}${info.truncated ? "+" : ""}`]);
        if (info.truncated) rows.push(["Примечание", "Показаны первые 100 000 записей"]);
      }
      if (info.mime) rows.push(["MIME", info.mime]);
      if (info.perms) rows.push(["Права", `${info.perms} (${info.mode_octal || ""})`]);
      if (info.owner) rows.push(["Владелец", `${info.owner}:${info.group} (${info.uid}:${info.gid})`]);
      if (info.mtime) rows.push(["Изменён", info.mtime]);
      if (info.oldest_mtime && info.oldest_mtime !== info.mtime) rows.push(["Самый старый", info.oldest_mtime]);
      if (info.ctime) rows.push(["Метаданные", info.ctime]);
      if (info.atime) rows.push(["Доступ", info.atime]);
      if (info.inode != null) rows.push(["Inode / Links", `${info.inode} / ${info.nlink}`]);
      if (info.etag) rows.push(["ETag", info.etag]);
      if (info.sha256) rows.push(["SHA-256", info.sha256]);

      $("fmInfoBody").innerHTML = rows
        .map(
          ([k, v]) =>
            `<div class="fm-info-row"><span class="fm-info-key">${escapeHtml(k)}</span><span class="fm-info-val mono">${escapeHtml(v)}</span></div>`
        )
        .join("");
    } catch (err) {
      $("fmInfoBody").innerHTML = `<div class="fm-empty" style="color:var(--danger);">Ошибка: ${escapeHtml(err.message)}</div>`;
    }
  });

  $("fmBtnCopyPath").addEventListener("click", async () => {
    const panel = fmActive();
    const selected = fmSelectedEntries(panel);
    const text = selected.length
      ? selected.map((e) => fmDisplayPath(panel.fs, e.path)).join("\n")
      : fmDisplayPath(panel.fs, panel.path);
    const ok = await copyToClipboard(text);
    showToast(ok ? `Скопировано: ${selected.length ? `${selected.length} пут.` : text}` : "Не удалось скопировать");
  });

  // Upload from smartphone
  $("fmBtnUpload").addEventListener("click", () => {
    $("fmUploadInput").value = "";
    $("fmUploadInput").click();
  });

  $("fmUploadCancelBtn").addEventListener("click", () => {
    fmState.uploadCancelled = true;
  });

  $("fmUploadInput").addEventListener("change", async (ev) => {
    const files = Array.from(ev.target.files || []);
    if (!files.length) return;
    const panelIdx = fmState.activePanel;
    const panel = fmState.panels[panelIdx];
    fmState.uploadCancelled = false;
    $("fmUploadModal").classList.add("open");
    $("fmUploadBar").style.width = "0%";
    $("fmUploadPct").textContent = "0%";

    let uploaded = 0;
    try {
      for (let i = 0; i < files.length; i += 1) {
        const file = files[i];
        if (fmState.uploadCancelled) break;
        $("fmUploadStatus").textContent = `[${i + 1}/${files.length}] ${file.name} (${fmFmtSize(file.size)})`;
        await fmUploadRawBlob({
          fs: panel.fs,
          dir: panel.path,
          name: file.name,
          blob: file,
          isCancelled: () => fmState.uploadCancelled,
          onProgress: (done, total) => {
            const pct = total > 0 ? Math.round((done / total) * 100) : 100;
            $("fmUploadBar").style.width = `${pct}%`;
            $("fmUploadPct").textContent = `${pct}%`;
          },
        });
        uploaded += 1;
      }
      if (fmState.uploadCancelled) {
        showToast(`Отменено (загружено ${uploaded}/${files.length})`);
      } else {
        showToast(`Загружено файлов: ${uploaded}`);
      }
      await loadFmPanel(panelIdx, true);
      loadFmUsage(true);
    } catch (err) {
      showToast(`Ошибка загрузки: ${err.message}`, 4000);
    } finally {
      $("fmUploadModal").classList.remove("open");
    }
  });

  // Archive create modal
  function closeFmArchiveModal() {
    $("fmArchiveModal").classList.remove("open");
  }
  $("closeFmArchiveModal").addEventListener("click", closeFmArchiveModal);
  $("fmArchiveCancelBtn").addEventListener("click", closeFmArchiveModal);

  $("fmBtnArchive").addEventListener("click", () => {
    const panel = fmActive();
    const selected = fmSelectedEntries(panel);
    if (!selected.length) {
      showToast("Отметьте файлы/папки для архивации");
      return;
    }
    const baseName = selected.length === 1 ? selected[0].name.replace(/\/+$/, "") : "archive";
    $("fmArchiveSourceInfo").textContent = `Выбрано элементов: ${selected.length} (${panel.fs.toUpperCase()})`;
    $("fmArchiveName").value = baseName;
    $("fmArchiveFormat").value = "zip";
    $("fmArchiveTarget").value = "current";
    $("fmArchiveModal").classList.add("open");
  });

  $("fmArchiveOkBtn").addEventListener("click", async () => {
    const srcPanel = fmActive();
    const selected = fmSelectedEntries(srcPanel);
    if (!selected.length) {
      closeFmArchiveModal();
      return;
    }
    const name = $("fmArchiveName").value.trim();
    const format = $("fmArchiveFormat").value;
    const dstIdx = $("fmArchiveTarget").value === "other" ? (fmState.activePanel === 0 ? 1 : 0) : fmState.activePanel;
    const dstPanel = fmState.panels[dstIdx];
    if (!name) {
      showToast("Укажите имя архива");
      return;
    }
    closeFmArchiveModal();
    showToast("Создание архива...");
    try {
      const res = await apiFetch("/api/fm/archive/create", {
        method: "POST",
        body: JSON.stringify({
          src_fs: srcPanel.fs,
          src_paths: selected.map((e) => e.path),
          dst_fs: dstPanel.fs,
          dst_dir: dstPanel.path,
          name,
          format,
        }),
      });
      showToast(`Архив создан (${fmFmtSize(res.size)})`);
      await loadFmPanel(dstIdx, true);
      loadFmUsage(true);
    } catch (err) {
      showToast(`Ошибка архивации: ${err.message}`, 4000);
    }
  });

  // Extract modal
  function closeFmExtractModal() {
    $("fmExtractModal").classList.remove("open");
    fmState.extractTarget = null;
  }
  $("closeFmExtractModal").addEventListener("click", closeFmExtractModal);
  $("fmExtractCancelBtn").addEventListener("click", closeFmExtractModal);

  $("fmBtnExtract").addEventListener("click", () => {
    const panel = fmActive();
    const selected = fmSelectedEntries(panel);
    if (selected.length !== 1 || !selected[0].is_archive) {
      showToast("Выберите один архив (.zip, .tar, .tar.gz)");
      return;
    }
    fmState.extractTarget = { fs: panel.fs, path: selected[0].path };
    $("fmExtractSourceInfo").textContent = fmDisplayPath(panel.fs, selected[0].path);
    $("fmExtractCurrentBtn").textContent = `В текущую (${fmDisplayPath(panel.fs, panel.path)})`;
    const other = fmOther();
    $("fmExtractOtherBtn").textContent = `В другую (${fmDisplayPath(other.fs, other.path)})`;
    $("fmExtractModal").classList.add("open");
  });

  $("fmExtractCurrentBtn").addEventListener("click", async () => {
    if (!fmState.extractTarget) return;
    const t = fmState.extractTarget;
    closeFmExtractModal();
    await runFmExtract(t.fs, t.path, fmState.activePanel);
  });

  $("fmExtractOtherBtn").addEventListener("click", async () => {
    if (!fmState.extractTarget) return;
    const t = fmState.extractTarget;
    closeFmExtractModal();
    await runFmExtract(t.fs, t.path, fmState.activePanel === 0 ? 1 : 0);
  });

  // ── Bot Management ────────────────────────────────────────
  async function loadBotStatus() {
    try {
      const data = await apiFetch("/api/bot/status");
      const bot = data.bot || {};
      const svc = (data.services || {}).bot || {};
      $("botSummary").innerHTML = `
        <div class="card" style="padding:10px;">
          <div class="card-title">Статус / PID</div>
          <div style="margin-top:4px;font-weight:700;">${svc.running ? `🟢 Работает (PID ${svc.pid})` : "🔴 Остановлен"}</div>
        </div>
        <div class="card" style="padding:10px;">
          <div class="card-title">Активная модель</div>
          <div class="mono" style="margin-top:4px;font-size:12px;">${escapeHtml(bot.model || "не выбрана")}</div>
          <div class="kpi-sub">${escapeHtml(bot.role || "")} / ${escapeHtml(bot.mode || "")}</div>
        </div>
        <div class="card" style="padding:10px;">
          <div class="card-title">Активный ключ / Админы</div>
          <div style="margin-top:4px;font-weight:700;">KEY ${bot.key_num || 1} · Админов: ${bot.admins_count || 1}</div>
        </div>
      `;

      const tasks = data.tasks || [];
      state.tasks = tasks;
      const modelOptions = $("taskModelOptions");
      if (modelOptions && Array.isArray(bot.models)) {
        modelOptions.innerHTML = bot.models
          .map((m) => `<option value="${escapeHtml(m)}"></option>`)
          .join("");
      }
      if (!tasks.length) {
        $("tasksContainer").innerHTML = `<div class="kpi-sub">Активных задач в планировщике нет.</div>`;
      } else {
        $("tasksContainer").innerHTML = `
          <div class="tasks-list">
            ${tasks
              .map(
                (t) => `
                <div class="task-card">
                  <div class="task-head">
                    <div class="task-meta">
                      <span class="badge mono">${escapeHtml(t.id)}</span>
                      <span class="badge info mono">${escapeHtml(t.cron)}</span>
                      <span class="badge mono">${escapeHtml(t.model)}</span>
                      ${t.protected ? `<span class="badge ok" title="Защищена от удаления ИИ">🔒</span>` : ""}
                    </div>
                    <div class="task-actions">
                      <button class="btn btn-sm" data-edit-task="${escapeHtml(t.id)}" title="Редактировать" aria-label="Редактировать">✏️</button>
                      <button class="btn btn-danger btn-sm" data-del-task="${escapeHtml(t.id)}" title="${t.protected ? "Снимите защиту в ✏️" : "Удалить"}" aria-label="Удалить" ${t.protected ? "disabled" : ""}>🗑</button>
                    </div>
                  </div>
                  <div class="task-prompt">${escapeHtml(t.prompt)}</div>
                </div>`
              )
              .join("")}
          </div>`;

        $("tasksContainer").querySelectorAll("[data-edit-task]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const taskObj = state.tasks.find((x) => x.id === btn.dataset.editTask);
            if (taskObj) openTaskModal(taskObj);
          });
        });

        $("tasksContainer").querySelectorAll("[data-del-task]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const tid = btn.dataset.delTask;
            const taskObj = state.tasks.find((x) => x.id === tid);
            if (taskObj && taskObj.protected) {
              showToast("Задача защищена — сначала снимите галочку в ✏️");
              return;
            }
            if (!confirm(`Удалить задачу ${tid}?`)) return;
            try {
              await apiFetch(`/api/bot/tasks/${encodeURIComponent(tid)}`, { method: "DELETE" });
              showToast(`Задача ${tid} удалена`);
              loadBotStatus();
            } catch (err) {
              showToast(`Ошибка: ${err.message}`);
            }
          });
        });
      }
    } catch (err) {
      showToast(`Ошибка статуса бота: ${err.message}`);
    }
  }

  async function loadLogs() {
    try {
      const source = $("logSourceSelect").value;
      const lines = $("logLinesSelect").value;
      const data = await apiFetch(`/api/bot/logs?source=${encodeURIComponent(source)}&lines=${encodeURIComponent(lines)}`);
      const viewer = $("logViewer");
      viewer.textContent = (data.lines || []).join("\n") || "(лог пуст)";
      viewer.scrollTop = viewer.scrollHeight;
    } catch (err) {
      $("logViewer").textContent = `Ошибка чтения лога: ${err.message}`;
    }
  }

  function openTaskModal(taskObj) {
    state.editingTaskId = taskObj.id;
    $("taskModalTitle").textContent = `Редактировать задачу #${taskObj.id}`;
    $("taskCron").value = taskObj.cron || "";
    $("taskModel").value = taskObj.model || "";
    $("taskPrompt").value = taskObj.prompt || "";
    $("taskProtected").checked = Boolean(taskObj.protected);
    $("taskModal").classList.add("open");
  }

  function closeTaskModal() {
    $("taskModal").classList.remove("open");
  }

  $("closeTaskModal").addEventListener("click", closeTaskModal);
  $("cancelTaskBtn").addEventListener("click", closeTaskModal);

  $("saveTaskBtn").addEventListener("click", async () => {
    if (!state.editingTaskId) return;
    const payload = {
      cron: $("taskCron").value,
      model: $("taskModel").value,
      prompt: $("taskPrompt").value,
      protected: $("taskProtected").checked,
    };
    try {
      await apiFetch(`/api/bot/tasks/${encodeURIComponent(state.editingTaskId)}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      showToast("Задача обновлена");
      closeTaskModal();
      loadBotStatus();
    } catch (err) {
      showToast(`Ошибка: ${err.message}`);
    }
  });

  $("refreshBotBtn").addEventListener("click", loadBotStatus);
  $("refreshLogsBtn").addEventListener("click", loadLogs);
  $("logSourceSelect").addEventListener("change", loadLogs);
  $("logLinesSelect").addEventListener("change", loadLogs);

  $("logAutoRefresh").addEventListener("change", (e) => {
    clearInterval(state.logsTimer);
    if (e.target.checked) {
      state.logsTimer = setInterval(() => {
        if (state.activeTab === "bot") loadLogs();
      }, 3000);
    }
  });

  $("botRestartBtn").addEventListener("click", async () => {
    if (!confirm("Перезапустить Telegram-бота? Панель пропадёт на ~3-5 секунд.")) return;
    try {
      await apiFetch("/api/bot/restart", { method: "POST" });
      showToast("Перезапуск бота запущен, ожидаю восстановления...", 5000);
      setTimeout(async () => {
        for (let i = 0; i < 10; i++) {
          await new Promise((r) => setTimeout(r, 1500));
          try {
            await loadBotStatus();
            await loadLogs();
            showToast("Бот успешно перезапущен!");
            return;
          } catch (_) {}
        }
      }, 2000);
    } catch (err) {
      showToast(`Ошибка рестарта: ${err.message}`);
    }
  });

  initApp();
})();

(() => {
  const { renderStackedBar, renderShareBars, getAppMeta, fmtTok } = window.MonitorCharts;

  const state = {
    snapshot: null,
    config: null,
    lastTokenSummary: null,
    lastSessions: [],
    lastHistory: null,
    recentAlerts: null,
    activeTab: "overview",
    tokenRange: "7d",
    tokenApp: "all",
    historyDays: 7,
    privacyMode: true,
    privacyInitialized: false,
    ws: null,
    wsOpen: false,
    // Browser ↔ local monitor service link. null = unknown yet. Never treated as an internet fault.
    localReachable: null,
    lastHttpAttempt: 0,
    // Local clock (seconds) when the current snapshot arrived; used to age snap.ts without trusting client clock.
    snapshotReceivedAt: null,
    probeInFlight: false,
    agyQuotaRefreshing: false,
    modalConfirmFn: null,
  };

  // When the config does not expose probe_interval_sec, assume a conservative 5 min cycle.
  const FALLBACK_PROBE_INTERVAL_SEC = 300;

  // ---------- Helpers ----------
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtTime(ts) {
    if (!ts) return "--";
    const d = new Date(Number(ts) * 1000);
    try {
      return d.toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai",
        hour12: false,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
    } catch (_) {
      return d.toLocaleString("zh-CN", { hour12: false });
    }
  }

  // Compact Beijing time "MM-DD HH:mm" for dense cards; full value goes into title attributes.
  function fmtShort(ts) {
    if (!ts) return "--";
    const d = new Date(Number(ts) * 1000);
    try {
      const parts = new Intl.DateTimeFormat("zh-CN", {
        timeZone: "Asia/Shanghai",
        hourCycle: "h23",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      }).formatToParts(d);
      const get = (type) => (parts.find((p) => p.type === type) || {}).value || "";
      return `${get("month")}-${get("day")} ${get("hour")}:${get("minute")}`;
    } catch (_) {
      return fmtTime(ts);
    }
  }

  function setHtml(el, markup) {
    if (el && el.innerHTML.trim() !== markup.trim()) el.innerHTML = markup;
  }

  function setText(el, text) {
    if (el && el.textContent !== text) el.textContent = text;
  }

  function safeRender(name, fn) {
    try {
      fn();
    } catch (err) {
      console.error(`[render:${name}]`, err);
    }
  }

  function maskIp(ip) {
    const s = String(ip || "").trim();
    if (!s || !state.privacyMode) return s;
    const parts = s.split(".");
    if (parts.length === 4) return `${parts[0]}.${parts[1]}.*.*`;
    if (s.includes(":")) return `${s.split(":").slice(0, 2).join(":")}:*:*`;
    return "***.***";
  }

  function maskEmail(email) {
    const s = String(email || "").trim();
    if (!s) return "";
    if (!state.privacyMode) return s;
    const at = s.indexOf("@");
    if (at <= 0) return "***";
    const local = s.slice(0, at);
    const domain = s.slice(at + 1);
    const head = local.slice(0, Math.min(3, Math.max(1, local.length - 2)));
    return `${head}***@${domain}`;
  }

  function maskDiagnosticText(value) {
    const text = String(value ?? "");
    if (!state.privacyMode) return text;
    return text
      .replace(/\b(?:\d{1,3}\.){3}\d{1,3}\b/g, (ip) =>
        ip.split(".").every((part) => Number(part) <= 255) ? maskIp(ip) : ip)
      .replace(/(?<![\da-f:])[\da-f:]*:[\da-f:]*:[\da-f:]*(?![\da-f:])/gi, (candidate) => {
        try {
          new URL(`http://[${candidate}]/`);
          return maskIp(candidate);
        } catch (_) {
          return candidate;
        }
      });
  }

  function renderDiagnosticStep(step) {
    if (typeof step !== "string" || !step.trim()) return "";
    const display = maskDiagnosticText(step);
    if (step.startsWith("Invoke-CommandInDesktopPackage") && display === step) {
      return `<li><div class="cmd-snippet"><span>${esc(display)}</span><button class="btn btn-outline btn-xs" data-copy-cmd="${esc(step)}">复制命令</button></div></li>`;
    }
    return `<li>${esc(display)}</li>`;
  }

  function setupPrivacyPreference(cfg) {
    if (state.privacyInitialized || !cfg?.privacy) return;
    state.privacyInitialized = true;
    state.privacyMode = cfg.privacy.privacy_mode_default !== false;
    updatePrivacyButton();
    if (state.snapshot) renderSnapshot(state.snapshot);
    if (state.lastTokenSummary) renderTokens(state.lastTokenSummary, state.lastSessions);
    if (state.lastHistory) renderHistory(state.lastHistory.netHist, state.lastHistory.alertsResp);
    if (window.MonitorProjects) window.MonitorProjects.refreshView();
  }

  function displaySettings() {
    const d = (state.snapshot && state.snapshot.display) || (state.config && state.config.display) || {};
    return {
      usdToCny: Number(d.usd_to_cny_rate || 7.25),
      showCny: d.show_cny !== false,
      timezone: d.timezone || "Asia/Shanghai",
      onboardingCompleted: !!d.onboarding_completed,
    };
  }

  function fmtUsd(v) {
    const n = Number(v || 0);
    return "$" + (n >= 10 ? n.toFixed(2) : n.toFixed(4));
  }

  function fmtDualCost(usdVal, cnyVal) {
    const ds = displaySettings();
    const usd = Number(usdVal || 0);
    const cny = cnyVal != null ? Number(cnyVal) : usd * ds.usdToCny;
    if (!ds.showCny) return fmtUsd(usd);
    const usdStr = "$" + (usd >= 10 ? usd.toFixed(2) : usd.toFixed(3));
    const cnyStr = "¥" + (cny >= 100 ? cny.toFixed(1) : cny.toFixed(2));
    return `${usdStr} / ${cnyStr}`;
  }

  function updatePrivacyButton() {
    const btn = $("#btn-privacy-mode");
    if (!btn) return;
    btn.textContent = state.privacyMode ? "隐私模式: 开" : "隐私模式: 关";
    btn.classList.toggle("btn-active-privacy", state.privacyMode);
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3800);
  }

  async function api(url, opts = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
    }
    return data;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      showToast("命令已复制到剪贴板，请自行核对后在 PowerShell 执行");
    } catch (_) {
      showToast("复制失败，请手动选中命令复制");
    }
  }

  // ---------- Modal ----------
  function openConfirmModal(title, body, extraHtml, onConfirm) {
    $("#modal-title").textContent = title;
    $("#modal-body").textContent = body;
    $("#modal-extra").innerHTML = extraHtml || "";
    state.modalConfirmFn = onConfirm;
    $("#confirm-modal").classList.remove("hidden");
  }
  function closeModal() {
    $("#confirm-modal").classList.add("hidden");
    state.modalConfirmFn = null;
  }
  $("#modal-cancel").addEventListener("click", closeModal);
  $("#modal-confirm").addEventListener("click", async () => {
    const fn = state.modalConfirmFn;
    if (!fn) return closeModal();
    $("#modal-confirm").disabled = true;
    try {
      await fn();
      closeModal();
    } catch (e) {
      showToast("操作失败：" + e.message);
    } finally {
      $("#modal-confirm").disabled = false;
    }
  });

  // ---------- Tabs ----------
  const tabButtons = $$(".tab[data-tab]");

  function activateTab(tab, opts = {}) {
    const btn = tabButtons.find((b) => b.dataset.tab === tab);
    if (!btn) return;
    state.activeTab = tab;
    tabButtons.forEach((b) => {
      const on = b === btn;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.tabIndex = on ? 0 : -1;
    });
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === "tab-" + tab));
    btn.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (opts.focusTab) btn.focus();
    if (tab === "tokens") loadTokens();
    if (tab === "projects" && window.MonitorProjects) window.MonitorProjects.load(false);
    if (tab === "history") loadHistory();
    if (tab === "settings") loadSettings();
  }

  tabButtons.forEach((btn, idx) => {
    btn.addEventListener("click", () => activateTab(btn.dataset.tab));
    btn.addEventListener("keydown", (e) => {
      const n = tabButtons.length;
      let next = null;
      if (e.key === "ArrowRight") next = (idx + 1) % n;
      else if (e.key === "ArrowLeft") next = (idx - 1 + n) % n;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = n - 1;
      if (next === null) return;
      e.preventDefault();
      activateTab(tabButtons[next].dataset.tab, { focusTab: true });
    });
  });

  $$("[data-goto-tab]").forEach((el) => {
    el.addEventListener("click", () => activateTab(el.dataset.gotoTab, { focusTab: true }));
  });

  $("#btn-open-network-details").addEventListener("click", () => {
    activateTab("network");
    const title = $("#network-details-title");
    title.focus({ preventScroll: true });
    title.scrollIntoView({ block: "start" });
  });

  // ---------- Privacy Mode & Diagnostic Export ----------
  $("#btn-privacy-mode").addEventListener("click", () => {
    state.privacyInitialized = true;
    state.privacyMode = !state.privacyMode;
    updatePrivacyButton();
    if (state.snapshot) renderSnapshot(state.snapshot);
    if (state.lastTokenSummary) renderTokens(state.lastTokenSummary, state.lastSessions);
    if (state.lastHistory) renderHistory(state.lastHistory.netHist, state.lastHistory.alertsResp);
    if (window.MonitorProjects) window.MonitorProjects.refreshView();
    showToast(state.privacyMode ? "已开启隐私模式（IP 后两段、路径与会话标题已打码）" : "已关闭隐私模式");
  });

  $("#btn-export-diag").addEventListener("click", () => {
    const a = document.createElement("a");
    a.href = "/api/actions/export-diagnostic";
    a.download = "ai-monitor-diagnostic-redacted.md";
    document.body.appendChild(a);
    a.click();
    a.remove();
    showToast("正在下载脱敏排障报告（已抹除用户名、IP、Key 与代理密码）");
  });

  // ---------- Onboarding ----------
  async function finishOnboarding(chosenMode) {
    try {
      const cfg = state.config ? structuredClone(state.config) : await api("/api/config");
      if (chosenMode) cfg.network_mode = chosenMode;
      cfg.display = cfg.display || {};
      cfg.display.onboarding_completed = true;
      const saved = await api("/api/config", { method: "PUT", body: JSON.stringify(cfg) });
      state.config = saved;
      $("#onboarding-card").classList.add("hidden");
      showToast(
        chosenMode === "domestic_relay"
          ? "已切换到国内直连 / 中转模式，正在重新探活"
          : "已确认海外代理模式，开始监控"
      );
    } catch (e) {
      showToast("保存模式失败: " + e.message);
    }
  }

  $("#btn-onboard-save").addEventListener("click", () => {
    const checked = document.querySelector('input[name="onboard-mode"]:checked');
    finishOnboarding(checked ? checked.value : "overseas_proxy");
  });
  $("#btn-onboard-dismiss").addEventListener("click", () => finishOnboarding(null));

  $("#link-codex-quota").addEventListener("click", (event) => {
    event.preventDefault();
    activateTab("overview");
    $("#codex-quota-panel").scrollIntoView({ block: "nearest" });
  });

  // ---------- Snapshot Rendering ----------
  function quotaWindowLabel(window) {
    const minutes = window.window_minutes;
    if (!minutes) return window.key === "primary" ? "主窗口" : "次窗口";
    if (minutes % 1440 === 0) return `${minutes / 1440} 天窗口`;
    if (minutes % 60 === 0) return `${minutes / 60} 小时窗口`;
    return `${Number(minutes.toFixed(2))} 分钟窗口`;
  }

  function snapshotClockSec() {
    const now = Date.now() / 1000;
    const serverTime = Number(state.snapshot?.ts);
    const received = state.snapshotReceivedAt;
    return serverTime > 0 && received ? serverTime + Math.max(0, now - received) : now;
  }

  function resetHasPassed(resetsAt) {
    const reset = Number(resetsAt);
    return Number.isFinite(reset) && reset > 0 && reset <= snapshotClockSec();
  }

  // Reset time in Beijing time; keeps "已过期" and "重置时间未提供" wording.
  function quotaResetText(resetsAt) {
    if (!resetsAt) return "重置时间未提供";
    if (resetHasPassed(resetsAt)) return `已过期（原定 ${fmtShort(resetsAt)} 重置）`;
    return `${fmtShort(resetsAt)} 重置`;
  }

  function quotaBar(pct, label) {
    const width = Math.max(0, Math.min(100, Number(pct)));
    return `<div class="qbar" role="progressbar" aria-label="${esc(label)}剩余额度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${esc(pct)}"><span style="width:${width}%"></span></div>`;
  }

  function fmtBurnRate(pctPerMin) {
    const v = Number(pctPerMin);
    if (!Number.isFinite(v) || v <= 0) return "0%/分";
    if (v < 0.01) return `${v.toFixed(3)}%/分`;
    if (v < 1) return `${v.toFixed(2)}%/分`;
    return `${v.toFixed(1)}%/分`;
  }

  function fmtEtaMinutes(mins) {
    const m = Number(mins);
    if (!Number.isFinite(m) || m <= 0) return "";
    if (m < 60) return `约 ${Math.max(1, Math.round(m))} 分钟耗尽`;
    if (m < 48 * 60) return `约 ${(m / 60).toFixed(1)} 小时耗尽`;
    return `约 ${(m / 1440).toFixed(1)} 天耗尽`;
  }

  function formatQuotaRateMeta(rateInfo, waiting) {
    if (waiting || !rateInfo || rateInfo.status === "awaiting_update") return null;
    if (rateInfo.status === "insufficient") {
      return {
        text: "速率 采样中…",
        title: "需至少 2 次间隔 ≥30 秒的同周期采样后计算每分钟消耗速率",
        warn: false,
      };
    }
    const spanTxt = rateInfo.span_minutes != null ? `${rateInfo.span_minutes} 分钟` : "近期";
    const deltaTxt = rateInfo.delta_pct != null ? `${rateInfo.delta_pct}%` : "0%";
    const cntTxt = rateInfo.sample_count ? `，共 ${rateInfo.sample_count} 次采样` : "";
    if (rateInfo.status === "idle") {
      if (Number.isFinite(rateInfo.pct_per_min) && rateInfo.pct_per_min > 0) {
        const lastRate = fmtBurnRate(rateInfo.pct_per_min);
        return {
          text: `近期无消耗（上次 ${lastRate}）`,
          title: `最近一次活跃窗口：${spanTxt}消耗 ${deltaTxt}${cntTxt}；超过 30 分钟无新记录`,
          warn: false,
        };
      }
      return {
        text: "0%/分（近期无消耗）",
        title: "超过 30 分钟无新增消耗记录",
        warn: false,
      };
    }
    if (!Number.isFinite(rateInfo.pct_per_min) || rateInfo.pct_per_min <= 0) {
      return {
        text: "速率 0%/分",
        title: `近 ${spanTxt}无额度消耗（${cntTxt.replace(/^，/, "") || "实时采样"}）`,
        warn: false,
      };
    }
    const rateStr = fmtBurnRate(rateInfo.pct_per_min);
    const etaStr = fmtEtaMinutes(rateInfo.eta_minutes);
    const shortSuffix = etaStr
      ? (rateInfo.runs_out_before_reset ? ` · ${etaStr}` : " · 预计够用至重置")
      : "";
    const detailEta = etaStr ? ` · 按当前速率${etaStr}` : "";
    return {
      text: `消耗 ${rateStr}${shortSuffix}`,
      title: `近 ${spanTxt}消耗 ${deltaTxt}${cntTxt}${detailEta}`,
      warn: !!rateInfo.runs_out_before_reset,
    };
  }

  function quotaRow({ label, amountText, badge, badgeCls, pct, resetsAt, low, rate }) {
    const rateHtml = rate
      ? `<span class="qrow-rate mono${rate.warn ? " qrow-rate-warn" : ""}" title="${esc(rate.title || "")}">${esc(rate.text)}</span>`
      : "";
    return `
      <div class="qrow${low ? " qrow-low" : ""}">
        <div class="qrow-top">
          <span class="qrow-label">${esc(label)}</span>
          ${badge ? `<span class="badge ${badgeCls || "badge-muted"}">${esc(badge)}</span>` : ""}
          <span class="qrow-value mono">${esc(amountText)}</span>
        </div>
        ${pct != null ? quotaBar(pct, label) : '<div class="qbar qbar-empty" aria-hidden="true"></div>'}
        <div class="qrow-meta">
          <span class="qrow-reset" title="${resetsAt ? esc(fmtTime(resetsAt) + "（北京时间）") : ""}">${esc(quotaResetText(resetsAt))}</span>
          ${rateHtml}
        </div>
      </div>`;
  }

  function renderCodexQuota(quota) {
    const content = $("#codex-quota-content");
    const windowsList = quota && Array.isArray(quota.windows) ? quota.windows : [];
    if (!windowsList.length) {
      setHtml(content, `
        <div class="quota-empty"><span class="badge badge-muted">未读取</span><span class="muted small">暂无 Codex 额度记录，可点「读取本地记录」。</span></div>
        <div class="quota-card-foot">来源：Codex 本地记录 / TokenTracker 本地快照</div>`);
      return;
    }

    const source = quota.source === "codex_cli"
      ? "Codex 官方 CLI · 每 5 分钟自动读取"
      : quota.source === "codex_session"
        ? "Codex 本地会话记录"
        : "TokenTracker 本地快照";
    const observed = quota.observed_at ? `${fmtShort(quota.observed_at)}（北京时间）` : "未知";
    const plan = quota.plan_type ? " · 套餐 " + quota.plan_type : "";
    const rows = windowsList.map((window) => {
      const label = quotaWindowLabel(window);
      const waiting = window.status === "awaiting_update" || resetHasPassed(window.resets_at);
      const hasAmount = Number.isFinite(window.remaining_pct) && !waiting;
      const rounded = hasAmount ? Number(window.remaining_pct.toFixed(4)) : null;
      // is_low is the backend's existing < 15% decision; keep it as the single source of truth.
      const amountText = waiting ? "等待更新"
        : !hasAmount ? "—"
        : window.is_low && rounded >= 15 ? "剩余不到 15%" : `剩余 ${rounded}%`;
      const badge = waiting ? "等待更新"
        : window.status === "historical" || state.localReachable === false ? "上次记录"
        : window.is_low ? "额度偏低"
        : window.status === "unknown" ? "额度未知" : "";
      const rateInfo = state.snapshot?.quota_rates?.codex?.[window.key];
      return quotaRow({
        label,
        amountText,
        badge: waiting ? "" : badge,
        badgeCls: window.is_low ? "badge-warn" : "badge-muted",
        pct: hasAmount ? window.remaining_pct : null,
        resetsAt: window.resets_at,
        low: !!window.is_low && hasAmount,
        rate: formatQuotaRateMeta(rateInfo, waiting),
      });
    }).join("");
    setHtml(content, `
      <div class="qrows">${rows}</div>
      <div class="quota-card-foot">
        <div>来源：${esc(source)}${esc(plan)}</div>
        <div title="${quota.observed_at ? esc(fmtTime(quota.observed_at)) : ""}">读取时间 ${esc(observed)}</div>
      </div>`);
  }

  const AGY_GROUPS = [
    { key: "gemini models", label: "Gemini 模型" },
    { key: "claude and gpt models", label: "Claude / GPT 模型" },
  ];
  const AGY_PERIOD_LABELS = new Map([["Weekly", "周额度"], ["Five Hour", "5 小时额度"], ["Daily", "每日额度"]]);
  const AGY_SOURCE = "来源：反重力官方 CLI · 每 5 分钟自动读取";

  function agyCard(title, bodyHtml, badge, footHtml) {
    const refreshLabel = state.agyQuotaRefreshing ? "读取中…" : "立即刷新";
    const disabledAttr = state.agyQuotaRefreshing ? " disabled" : "";
    return `
      <article class="quota-card">
        <div class="quota-card-head">
          <h3>反重力 · ${esc(title)}</h3>
          <div class="quota-card-head-actions">
            ${badge ? `<span class="badge badge-muted">${esc(badge)}</span>` : ""}
            <button type="button" class="btn btn-outline btn-xs" data-refresh-agy-quota${disabledAttr}>${refreshLabel}</button>
          </div>
        </div>
        <div class="quota-card-body">${bodyHtml}</div>
        <div class="quota-card-foot">${footHtml}</div>
      </article>`;
  }

  function renderAntigravityQuota(quota) {
    const content = $("#antigravity-quota-content");
    const observation = quota?.observation;
    if (!observation) {
      const message = quota?.status === "cli_missing" ? "未检测到 Antigravity CLI"
        : quota?.status === "unavailable" ? "暂时无法读取额度，稍后自动重试"
        : "正在读取反重力额度…";
      const badge = quota?.status === "cli_missing" || quota?.status === "unavailable" ? "未读取" : "";
      setHtml(content, AGY_GROUPS.map((g) =>
        agyCard(g.label, `<p class="muted small">${esc(message)}</p>`, badge, `<div>${esc(AGY_SOURCE)}</div>`)
      ).join(""));
      return;
    }

    const groups = Array.isArray(observation.groups) ? observation.groups : [];
    const findGroup = (key) => groups.find((g) => String(g.name || "").toLowerCase() === key);
    const known = new Set(AGY_GROUPS.map((g) => g.key));
    const extra = groups.filter((g) => !known.has(String(g.name || "").toLowerCase()));
    const ordered = [
      ...AGY_GROUPS.map((g) => ({ meta: g, group: findGroup(g.key) })),
      ...extra.map((g) => ({ meta: { key: g.name, label: g.name }, group: g })),
    ];

    const observedText = observation.observed_at ? `${fmtShort(observation.observed_at)}（北京时间）` : "未知";
    const acctEmail = observation.account_email ? maskEmail(observation.account_email) : "";
    const acctLine = acctEmail
      ? `<div title="${state.privacyMode ? "关闭右上角隐私模式可查看完整邮箱" : esc(observation.account_email)}">当前账号 <span class="mono">${esc(acctEmail)}</span></div>`
      : "";
    const mismatchLine = observation.desktop_login_newer && acctEmail
      ? `<div class="foot-warn">检测到桌面端于 ${esc(fmtShort(observation.desktop_login_ts))} 换号/登录，CLI 仍为 ${esc(acctEmail)}；请在终端运行 <code>agy</code> 执行 <code>/logout</code> 后重新 <code>/login</code>，再点「立即刷新」同步</div>`
      : "";
    const retry = quota.status === "unavailable" ? '<div class="foot-warn">最近一次读取失败，稍后自动重试</div>' : "";
    const foot = `
      <div>${esc(AGY_SOURCE)}</div>
      ${acctLine}
      <div title="${observation.observed_at ? esc(fmtTime(observation.observed_at)) : ""}">读取时间 ${esc(observedText)}</div>
      ${mismatchLine}
      ${retry}`;
    const histBadge = observation.historical || state.localReachable === false ? "上次记录" : "";

    setHtml(content, ordered.map(({ meta, group }) => {
      if (!group) {
        return agyCard(meta.label, '<p class="muted small">本次读取未包含该模型组。</p>', "未读取", foot);
      }
      const agyGroupRates = state.snapshot?.quota_rates?.antigravity?.[String(group.name || "").toLowerCase()];
      const rows = (group.windows || []).map((window) => {
        const period = AGY_PERIOD_LABELS.get(window.period) || window.period;
        const waiting = window.status === "awaiting_update" || resetHasPassed(window.resets_at);
        const hasAmount = Number.isFinite(window.remaining_pct) && !waiting;
        const amountText = waiting ? "等待更新"
          : hasAmount ? "剩余 " + Number(window.remaining_pct.toFixed(4)) + "%" : "额度未知";
        const rateInfo = agyGroupRates?.[window.period];
        return quotaRow({
          label: period,
          amountText,
          pct: hasAmount ? window.remaining_pct : null,
          resetsAt: window.resets_at,
          rate: formatQuotaRateMeta(rateInfo, waiting),
        });
      }).join("");
      return agyCard(meta.label, rows ? `<div class="qrows">${rows}</div>` : '<p class="muted small">暂无窗口数据</p>', histBadge, foot);
    }).join(""));
  }

  // ---------- Network conclusion (pure logic, verifiable with sample snapshots) ----------
  const SEVERITY_RANK = { critical: 0, warning: 1, info: 2 };

  function probeIntervalSec(cfg, snap) {
    const candidates = [
      cfg?.intervals?.probe_interval_sec,
      cfg && cfg.probes && cfg.probes.probe_interval_sec,
      cfg && cfg.probe_interval_sec,
      snap && snap.probe_interval_sec,
    ];
    for (const v of candidates) {
      const n = Number(v);
      if (Number.isFinite(n) && n > 0) return n;
    }
    return null;
  }

  function topSteps(item) {
    return (item.manual_steps || []).filter((s) => typeof s === "string" && s.trim()).slice(0, 3);
  }

  /**
   * ctx: { nowSec, receivedAtSec, intervalSec, localReachable, probeInFlight }
   * Uses probes.ts (real probe time). snap.ts is only used to age the snapshot against server time.
   */
  function deriveNetworkSummary(snap, ctx = {}) {
    const flags = [];
    if (ctx.localReachable === false) flags.push({ cls: "badge-crit", text: "本地服务断开 · 显示上次记录" });
    if (ctx.probeInFlight) flags.push({ cls: "badge-info", text: "探测中" });
    const base = { tone: "pending", icon: "…", title: "", meta: "", issue: null, steps: [], moreConfirmed: 0, flags };

    const probes = snap && snap.probes;
    const probeTs = probes && Number(probes.ts) > 0 ? Number(probes.ts) : null;
    if (ctx.localReachable === false) {
      return {
        ...base,
        tone: "stale",
        icon: "×",
        title: "与本地监控服务断开",
        meta: probeTs ? `上次探测 ${fmtTime(probeTs)}（北京时间）` : "尚未从本地监控服务取得探测记录",
      };
    }
    if (!probeTs) {
      return { ...base, title: "探测中", meta: "首次探测尚未完成，暂不判断网络状态" };
    }

    const nowSec = ctx.nowSec || Date.now() / 1000;
    const snapAge = ctx.receivedAtSec ? Math.max(0, nowSec - ctx.receivedAtSec) : 0;
    const snapTs = Number(snap.ts) > 0 ? Number(snap.ts) : null;
    const probeAge = snapTs ? Math.max(0, snapTs - probeTs) + snapAge : Math.max(0, nowSec - probeTs);
    const interval = ctx.intervalSec || FALLBACK_PROBE_INTERVAL_SEC;
    const stale = probeAge > interval * 2;
    const timeText = `最近探测 ${fmtTime(probeTs)}（北京时间）`;

    const diag = snap.diagnostics || null;
    const confirmed = ((diag && diag.confirmed_issues) || [])
      .map((item, i) => ({ item, i }))
      .sort((a, b) => (SEVERITY_RANK[a.item.severity] ?? 3) - (SEVERITY_RANK[b.item.severity] ?? 3) || a.i - b.i)
      .map((x) => x.item);
    const clues = (diag && diag.suspected_clues) || [];
    const withIssue = (top) => (top ? { issue: top, steps: topSteps(top), moreConfirmed: confirmed.length - 1 } : {});

    if (snap.offline_history_mode) {
      return {
        ...base,
        tone: "warn",
        icon: "×",
        title: "当前探测不可达",
        meta: `外网探测通道均未连通 · ${timeText}${stale ? " · 上次诊断已过期" : ""}`,
        ...withIssue(!stale && confirmed[0]),
      };
    }

    if (stale) {
      const last = confirmed.length ? `上次记录 ${confirmed.length} 项已确认故障`
        : clues.length ? `上次记录 ${clues.length} 条待核实线索`
        : "上次记录未发现故障";
      return { ...base, tone: "stale", icon: "◷", title: "上次诊断已过期", meta: `${timeText} · ${last} · 可点「立即探测」更新` };
    }

    if (!diag) {
      return { ...base, title: "暂无诊断结果", meta: `${timeText} · 诊断尚未生成，暂不判断` };
    }

    if (confirmed.length) {
      const top = confirmed[0];
      return {
        ...base,
        tone: top.severity === "critical" ? "crit" : "warn",
        icon: "!",
        title: "已确认故障：" + (top.title || "未命名问题"),
        meta: timeText,
        ...withIssue(top),
      };
    }

    if (clues.length) {
      return {
        ...base,
        tone: "check",
        icon: "?",
        title: `待核实：${clues.length} 条线索需人工确认`,
        meta: `${clues[0].title ? clues[0].title + " · " : ""}${timeText}`,
      };
    }

    return { ...base, tone: "ok", icon: "✓", title: "最近诊断正常", meta: timeText };
  }

  window.MonitorLogic = { deriveNetworkSummary, probeIntervalSec };

  function renderNetworkSummary() {
    const model = deriveNetworkSummary(state.snapshot, {
      nowSec: Date.now() / 1000,
      receivedAtSec: state.snapshotReceivedAt,
      intervalSec: probeIntervalSec(state.config, state.snapshot),
      localReachable: state.localReachable,
      probeInFlight: state.probeInFlight,
    });
    const box = $("#overview-network-summary");
    const cls = `net-summary tone-${model.tone}`;
    if (box.className !== cls) box.className = cls;
    setText($("#net-summary-icon"), model.icon);
    setText($("#net-summary-title"), maskDiagnosticText(model.title));
    setText($("#net-summary-meta"), maskDiagnosticText(model.meta));
    setHtml($("#net-summary-flags"), model.flags.map((f) => `<span class="badge ${f.cls}">${esc(f.text)}</span>`).join(""));

    const body = $("#net-summary-body");
    if (!model.issue) {
      body.classList.add("hidden");
      setHtml(body, "");
      return;
    }
    const steps = model.steps.map(renderDiagnosticStep).join("");
    const more = model.moreConfirmed > 0
      ? `<p class="net-more">另有 ${model.moreConfirmed} 项已确认问题，见「完整排查」。</p>`
      : "";
    const markup = `
      ${model.issue.detail ? `<p class="net-issue-detail">${esc(maskDiagnosticText(model.issue.detail))}</p>` : ""}
      ${steps ? `<ol class="net-steps" aria-label="排查建议">${steps}</ol>` : ""}
      ${more}`;
    if (body.innerHTML.trim() !== markup.trim()) {
      body.innerHTML = markup;
      body.querySelectorAll("[data-copy-cmd]").forEach((btn) => {
        btn.addEventListener("click", () => copyText(btn.dataset.copyCmd));
      });
    }
    body.classList.remove("hidden");
  }

  function renderTopbar(snap) {
    if (snap.version) {
      $("#app-version-badge").textContent = "v" + snap.version;
    }

    const diag = snap.diagnostics || {};
    const status = diag.severity || snap.status || "healthy";
    $("#global-status-dot").className = `status-dot ${status}`;

    // Network mode pill
    const isRelay = snap.network_mode === "domestic_relay";
    $("#top-network-mode").textContent = isRelay ? "国内中转" : "海外代理";
    $("#top-network-mode").style.color = isRelay ? "#7dd3fc" : "var(--text)";

    // Offline history banner
    $("#offline-banner").classList.toggle("hidden", !snap.offline_history_mode);

    // Onboarding visibility
    const showOnboard = snap.display && snap.display.onboarding_completed === false;
    $("#onboarding-card").classList.toggle("hidden", !showOnboard);

    // Topbar metrics
    const audit = snap.proxy_audit || {};
    const tunTag = audit.has_active_tun ? "TUN ON" : "TUN OFF";
    const portTag = audit.primary_proxy_port ? `:${audit.primary_proxy_port}` : "无端口";
    $("#top-proxy").textContent = `${portTag} · ${tunTag}`;

    const eip = (snap.probes || {}).primary_exit_ip;
    if (eip && eip.ok) {
      const riskyNow = !isRelay && !!eip.is_risky;
      const riskMark = riskyNow ? " [受限!]" : "";
      $("#top-exit-ip").textContent = `${eip.country || "?"} ${maskIp(eip.ip)}${riskMark}`;
      $("#top-exit-ip").style.color = riskyNow ? "var(--red)" : "var(--text)";
    } else {
      $("#top-exit-ip").textContent = snap.offline_history_mode ? "离线模式" : "探测中 / 不可达";
      $("#top-exit-ip").style.color = "var(--text-muted)";
    }

    const todayTok = snap.today_tokens || {};
    $("#top-today-tokens").textContent = fmtTok(todayTok.total_tokens || 0);
    $("#top-today-cost").textContent = fmtDualCost(todayTok.cost_usd || 0, todayTok.cost_cny);
    $("#last-updated").textContent = snap.ts ? "快照生成于 " + fmtTime(snap.ts) + "（北京时间）" : "";
  }

  // Call this only for snapshots freshly received from the local service.
  function ingestSnapshot(snap) {
    if (!snap || typeof snap !== "object") return;
    state.snapshotReceivedAt = Date.now() / 1000;
    renderSnapshot(snap);
  }

  function renderSnapshot(snap) {
    if (!snap || typeof snap !== "object") return;
    state.snapshot = snap;
    if (!state.snapshotReceivedAt) state.snapshotReceivedAt = Date.now() / 1000;
    const isRelay = snap.network_mode === "domestic_relay";
    const audit = snap.proxy_audit || {};

    // Each block renders independently so a malformed field only affects its own block.
    safeRender("network-summary", renderNetworkSummary);
    safeRender("codex-quota", () => renderCodexQuota(snap.codex_quota));
    safeRender("antigravity-quota", () => renderAntigravityQuota(snap.antigravity_quota));
    safeRender("topbar", () => renderTopbar(snap));
    safeRender("alerts", () => renderAlertsBanner(snap.alerts));
    safeRender("diagnostics", () => renderDiagnostics(snap.diagnostics || {}));
    safeRender("proxy-audit", () => renderProxyAudit(audit, snap.proxy_daemons || [], snap.mihomo || {}));
    safeRender("app-cards", () => renderAppCards(snap.apps || [], audit));
    safeRender("connections", () => renderConnections(snap.apps || []));
    safeRender("probes", () => renderProbes(snap.probes, isRelay));
    safeRender("gemini-web", renderGeminiWeb);
    safeRender("relays", () => renderDiscoveredRelays(audit.discovered_relays || []));
    safeRender("projects-brief", () => {
      if (window.MonitorProjects) window.MonitorProjects.renderOverviewBrief(snap.projects_brief);
    });
  }

  async function refreshOverviewAlerts() {
    try {
      const result = await api("/api/alerts?limit=3");
      if (Array.isArray(result.history)) state.recentAlerts = result.history.slice(0, 3);
      renderAlertsBanner(state.snapshot?.alerts);
    } catch (_) {
      // Retain the last known alert list while the local service is unavailable.
    }
  }

  function renderAlertsBanner(alertState) {
    const box = $("#alert-banner");
    const activeList = (alertState && Array.isArray(alertState.active_alerts)) ? alertState.active_alerts : [];
    const activeKeys = new Set(activeList.map((x) => x.dedup_key).filter(Boolean));
    const hasLiveState = !!(alertState && Array.isArray(alertState.active_alerts));
    const alerts = state.recentAlerts?.length ? state.recentAlerts : activeList.slice(0, 3);
    $("#overview-alerts-empty").classList.toggle("hidden", alerts.length > 0);
    if (!alerts.length) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    box.innerHTML = alerts
      .map((a) => {
        const isPointInTime = a.resolved_at != null && a.ts != null && Math.abs(Number(a.resolved_at) - Number(a.ts)) < 1;
        const isResolved = a.resolved_at != null;
        const isStillActive = !isResolved && (!hasLiveState || !a.dedup_key || activeKeys.has(a.dedup_key));
        const cardCls = isStillActive ? esc(a.severity || "info") : "resolved";

        let statusBadge;
        if (isStillActive) {
          const bCls = a.severity === "critical" ? "badge-crit" : a.severity === "warning" ? "badge-warn" : "badge-info";
          statusBadge = `<span class="badge ${bCls}">活跃中</span>`;
        } else if (isPointInTime) {
          statusBadge = '<span class="badge badge-info">事件通知</span>';
        } else if (isResolved) {
          statusBadge = `<span class="badge badge-ok" title="恢复时间 ${esc(fmtTime(a.resolved_at))}">已恢复 ${esc(fmtShort(a.resolved_at))}</span>`;
        } else {
          statusBadge = '<span class="badge badge-muted">历史记录</span>';
        }

        const timeHtml = a.ts
          ? `<span class="alert-item-time mono" title="${esc(fmtTime(a.ts))}">${esc(fmtShort(a.ts))}</span>`
          : "";

        return `
          <div class="alert-item ${cardCls}">
            <div>
              <div class="alert-item-head">
                <strong>${esc(maskDiagnosticText(a.title))}</strong>
                ${timeHtml}
              </div>
              <p>${esc(maskDiagnosticText(a.detail))}</p>
            </div>
            <div class="alert-item-badges">
              ${statusBadge}
              <span class="badge badge-muted">${esc(a.category || "ALERT")}</span>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderDiagItemList(items, emptyText) {
    if (!items || !items.length) {
      return `<div class="muted small">${esc(emptyText)}</div>`;
    }
    return items
      .map((item) => {
        const badgeCls =
          item.severity === "critical" ? "badge-crit" : item.severity === "warning" ? "badge-warn" : "badge-info";
        const badgeLbl = item.severity === "critical" ? "严重" : item.severity === "warning" ? "警告" : "提示";
        const steps = (item.manual_steps || []).map(renderDiagnosticStep).join("");
        return `
          <div class="diag-item ${esc(item.severity || "info")}">
            <div class="diag-item-title">
              <span class="badge ${badgeCls}">${badgeLbl}</span>
              <span>${esc(maskDiagnosticText(item.title))}</span>
            </div>
            <p class="diag-item-detail">${esc(maskDiagnosticText(item.detail))}</p>
            ${steps ? `<ol class="diag-steps">${steps}</ol>` : ""}
          </div>
        `;
      })
      .join("");
  }

  function renderDiagnostics(diag) {
    const panel = $("#diagnostics-panel");
    const sev = diag.severity || "healthy";
    panel.classList.remove("warning", "critical");
    if (sev === "warning" || sev === "critical") panel.classList.add(sev);

    $("#diag-headline").textContent = maskDiagnosticText(diag.headline || "正在初始化监控与探活…");

    const clockEl = $("#diag-clock-badge");
    if (diag.clock_skew_sec != null) {
      const skew = Math.abs(Number(diag.clock_skew_sec));
      clockEl.classList.remove("hidden");
      clockEl.className = skew >= 120 ? "badge badge-crit mono" : "badge badge-ok mono";
      clockEl.textContent = `时钟偏差 ${skew.toFixed(0)}s`;
    } else {
      clockEl.classList.add("hidden");
    }

    const confirmed = diag.confirmed_issues || [];
    const clues = diag.suspected_clues || [];

    const cBadge = $("#diag-confirmed-count");
    cBadge.textContent = String(confirmed.length);
    cBadge.className = confirmed.length ? "badge badge-crit" : "badge badge-ok";

    const qBadge = $("#diag-clues-count");
    qBadge.textContent = String(clues.length);
    qBadge.className = clues.length ? "badge badge-warn" : "badge badge-muted";

    $("#diag-confirmed-list").innerHTML = renderDiagItemList(confirmed, "未发现已确认故障。");
    $("#diag-clues-list").innerHTML = renderDiagItemList(clues, "暂无待排查线索。");

    panel.querySelectorAll("[data-copy-cmd]").forEach((btn) => {
      btn.addEventListener("click", () => copyText(btn.dataset.copyCmd));
    });
  }

  function renderProxyAudit(audit, daemons, mihomo) {
    const wininet = audit.wininet || {};
    const envs = audit.env_vars || { user: {}, machine: {} };
    const envPairs = [
      ...Object.entries(envs.user || {}).map(([k, v]) => `用户 ${k}=${v}`),
      ...Object.entries(envs.machine || {}).map(([k, v]) => `系统 ${k}=${v}`),
    ];
    const tunNames = (audit.tun_adapters || [])
      .map((t) => `${t.name}(${(t.ipv4 || []).map(maskIp).join(",")})`)
      .join(" / ");
    const runningDaemons = daemons.filter((d) => d.running);
    const daemonText = runningDaemons.length
      ? runningDaemons.map((d) => `${d.name}:${(d.proxy_ports || []).join(",") || "运行中"}`).join(" · ")
      : "未检测到运行中的代理";

    const msixCodex = (audit.msix_proxies || {}).chatgpt_codex;
    let msixVal = "未安装 / 未检查";
    let msixBadge = '<span class="badge badge-muted">N/A</span>';
    if (msixCodex && msixCodex.installed) {
      msixVal = msixCodex.enabled ? msixCodex.server || "已开启(空)" : `未开启 (${msixCodex.server || "空"})`;
      const drifted = (audit.conflicts || []).some((c) => c.id === "MSIX_PROXY_DRIFT:chatgpt_codex");
      msixBadge = drifted
        ? '<span class="badge badge-crit">异常漂移</span>'
        : '<span class="badge badge-ok">一致</span>';
    }

    const mihomoBadge = mihomo.connected
      ? `<span class="badge badge-ok">${esc(mihomo.controller_name || "已连接")}</span>`
      : '<span class="badge badge-muted">未连接</span>';

    const isMac = wininet.source === "macos_scutil";
    const sysProxyTitle = isMac ? "macOS 系统代理" : "Windows 系统代理";
    const sysProxySub = isMac ? "scutil --proxy 系统网络设置" : "WinINET HKCU Internet Settings";
    const envSub = isMac ? "Shell 环境变量（已脱敏凭据）" : "HKCU / HKLM（已脱敏凭据）";
    const msixCardHtml = isMac
      ? ""
      : `
      <div class="audit-card">
        <div class="audit-label"><span>Codex MSIX 虚拟注册表</span>${msixBadge}</div>
        <div class="audit-value mono">${esc(msixVal)}</div>
        <div class="audit-sub">OpenAI.Codex 只读差异检测</div>
      </div>`;

    $("#proxy-audit-grid").innerHTML = `
      <div class="audit-card">
        <div class="audit-label"><span>${sysProxyTitle}</span>${wininet.enabled ? '<span class="badge badge-info">已开启</span>' : '<span class="badge badge-muted">关闭</span>'}</div>
        <div class="audit-value mono">${esc(wininet.server || "直连 / 未设置")}</div>
        <div class="audit-sub">${sysProxySub}</div>
      </div>
      ${msixCardHtml}
      <div class="audit-card">
        <div class="audit-label"><span>运行中代理内核</span>${runningDaemons.length > 1 ? '<span class="badge badge-warn">多代理</span>' : '<span class="badge badge-ok">正常</span>'}</div>
        <div class="audit-value mono">${esc(daemonText)}</div>
        <div class="audit-sub">TUN 网卡: ${esc(tunNames || "无")}</div>
      </div>
      <div class="audit-card">
        <div class="audit-label"><span>全局代理环境变量</span><span class="badge badge-muted">${envPairs.length} 项</span></div>
        <div class="audit-value mono">${esc(envPairs.join("; ") || "未设置")}</div>
        <div class="audit-sub">${envSub}</div>
      </div>
      <div class="audit-card">
        <div class="audit-label"><span>Mihomo 控制接口</span>${mihomoBadge}</div>
        <div class="audit-value mono">${esc(mihomo.controller_url || "未开启")}</div>
        <div class="audit-sub">${mihomo.connected ? `当前追踪 ${(mihomo.connections || []).length} 条代理连接` : "系统级 TCP + 出口 IP 模式"}</div>
      </div>
    `;

    const hintEl = $("#mihomo-hint-bar");
    if (mihomo.hint) {
      hintEl.textContent = mihomo.hint;
      hintEl.classList.remove("hidden");
    } else {
      hintEl.classList.add("hidden");
    }
  }

  function supportLevelBadge(level) {
    if (level === "verified_full") return '<span class="badge badge-ok">已验证完整支持</span>';
    if (level === "experimental") return '<span class="badge badge-warn">实验性</span>';
    return '<span class="badge badge-info">仅网络监控</span>';
  }

  function renderAppCards(apps, audit) {
    const grid = $("#app-cards");
    const sel = $("#conn-app-filter");
    const prevSel = sel.value;
    sel.innerHTML =
      '<option value="all">全部应用</option>' +
      apps.map((a) => `<option value="${esc(a.id)}">${esc(a.name)}</option>`).join("");
    if (apps.some((a) => a.id === prevSel)) sel.value = prevSel;

    grid.innerHTML = apps
      .map((app) => {
        const statusBadge = app.running
          ? `<span class="badge badge-ok">运行中 · ${app.process_count} 进程</span>`
          : `<span class="badge badge-muted">未运行</span>`;

        const envEntries = Object.entries(app.proxy_env || {});
        let effectiveProxy = envEntries.length
          ? envEntries.map(([k, v]) => `${k}=${v}`).join(", ")
          : "跟随系统代理 / TUN";
        const msix = (audit.msix_proxies || {})[app.id];
        if (msix && msix.installed && msix.enabled && msix.server && !envEntries.length) {
          effectiveProxy = `MSIX: ${msix.server}`;
        }

        const listens = (app.listening_ports || []).slice(0, 8);
        const listenHtml = listens.length
          ? listens.map((l) => `<span class="badge badge-info mono">${esc(l.ip)}:${l.port}</span>`).join("")
          : '<span class="muted small">无本地监听端口</span>';

        return `
          <div class="app-card" style="border-top-color:${esc(app.color || "#38bdf8")}">
            <div class="app-card-top">
              <div>
                <div class="app-card-name-row">
                  <span class="app-card-name">${esc(app.name)}</span>
                  ${supportLevelBadge(app.support_level)}
                </div>
                <div class="muted small mono">${esc(effectiveProxy)}</div>
              </div>
              ${statusBadge}
            </div>
            <div class="app-card-stats">
              <div class="stat-mini"><div class="k">外部连接</div><div class="v mono">${app.external_conn_count}</div></div>
              <div class="stat-mini"><div class="k">本地回环</div><div class="v mono">${app.loopback_conn_count}</div></div>
              <div class="stat-mini"><div class="k">内存占用</div><div class="v mono">${app.total_rss_mb} MB</div></div>
            </div>
            <div class="small muted">本地监听端口</div>
            <div class="port-tags">${listenHtml}</div>
          </div>
        `;
      })
      .join("");
  }

  function renderConnections(apps) {
    const tbody = $("#connections-tbody");
    const appFilter = $("#conn-app-filter").value;
    const hideLoopback = $("#conn-hide-loopback").checked;

    const rows = [];
    for (const app of apps) {
      if (appFilter !== "all" && app.id !== appFilter) continue;
      for (const c of app.connections || []) {
        if (hideLoopback && c.is_loopback) continue;
        rows.push({ ...c, app_color: app.color });
      }
    }

    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">当前筛选条件下无活跃 TCP 连接</td></tr>';
      return;
    }

    tbody.innerHTML = rows
      .slice(0, 120)
      .map((c) => {
        const extra =
          c.domain || c.outbound_node
            ? `<span class="mono">${esc(c.domain || "-")}</span> ${c.outbound_node ? `<span class="badge badge-info">${esc(c.outbound_node)}</span>` : ""} ${c.rule ? `<span class="muted small">${esc(c.rule)}</span>` : ""}`
            : '<span class="muted small">--</span>';
        const stClass = c.status === "ESTABLISHED" ? "badge-ok" : "badge-muted";
        return `
          <tr>
            <td><span class="legend-swatch" style="display:inline-block;background:${esc(c.app_color || "#38bdf8")};margin-right:6px"></span>${esc(c.app_name)}</td>
            <td class="mono">${esc(c.process_name)} <span class="muted">(${c.pid})</span></td>
            <td class="mono">${esc(c.local_addr)}:${c.local_port}</td>
            <td class="mono">${esc(c.remote_addr || "-")}:${c.remote_port || "-"}</td>
            <td><span class="badge ${stClass}">${esc(c.status)}</span></td>
            <td>${extra}</td>
          </tr>
        `;
      })
      .join("");
  }

  function renderGeminiWeb() {
    const snap = state.snapshot;
    const output = $("#gemini-web-routes");
    const updated = $("#gemini-web-updated");
    if (snap?.network_mode === "domestic_relay") {
      setText(updated, "国内直连 / 中转模式");
      setHtml(output, '<span class="muted small">当前模式已暂停官方网页探测</span>');
      return;
    }

    const probes = snap?.probes;
    const routes = Object.values(probes?.channels || {}).flatMap((channel) => {
      const endpoint = (channel.endpoints || []).find((item) =>
        item.target_id === "google_gemini_web" ||
        String(item.url || "").replace(/\/+$/, "") === "https://gemini.google.com/app");
      return endpoint ? [{ label: channel.label, endpoint }] : [];
    });
    if (!routes.length) {
      setText(updated, state.localReachable === false ? "与本地监控服务断开" : "等待首次探测");
      setHtml(output, "");
      return;
    }

    const probeTime = Number(probes.ts);
    const interval = probeIntervalSec(state.config, snap) || FALLBACK_PROBE_INTERVAL_SEC;
    const historical = state.localReachable === false || (probeTime > 0 && snapshotClockSec() - probeTime > 2 * interval);
    setText(updated, probeTime > 0 ? `${historical ? "上次探测" : "最近探测"} ${fmtShort(probeTime)}（北京时间）` : "探测时间未知");
    setHtml(output, routes.map(({ label, endpoint }) => {
      const error = { dns: "DNS 解析失败", timeout: "连接超时", ssl_tls: "TLS 连接失败", connect: "连接失败" };
      const status = endpoint.ok ? "可达" : endpoint.status_code ? "响应异常" : error[endpoint.error_kind] || "探测失败";
      const http = endpoint.status_code ? `HTTP ${endpoint.status_code}` : "";
      const latency = Number.isFinite(endpoint.latency_ms) ? `${Math.round(endpoint.latency_ms)} ms` : "";
      const details = [http, latency].filter(Boolean).join(" · ");
      const tone = historical ? "badge-muted" : endpoint.ok ? "badge-ok" : "badge-warn";
      return `<div class="gemini-web-route">
        <span>${esc(maskDiagnosticText(label))}</span>
        <span class="badge ${tone}">${esc(status)}</span>
        ${details ? `<span class="muted small mono">${esc(details)}</span>` : ""}
      </div>`;
    }).join(""));
  }

  function renderProbes(probes, isRelay) {
    const grid = $("#probe-channels-grid");
    if (!probes || !probes.channels) {
      grid.innerHTML = '<div class="empty-cell">正在执行网络探活，请稍候...</div>';
      return;
    }
    $("#probe-time").textContent = "上次探活: " + fmtTime(probes.ts) + " (UTC+8)";
    const channels = Object.values(probes.channels);
    grid.innerHTML = channels
      .map((ch) => {
        const eip = ch.exit_ip || {};
        const risky = !isRelay && !!eip.is_risky;
        const ipBadge = !eip.ok
          ? '<span class="badge badge-crit">出口探测失败</span>'
          : risky
            ? `<span class="badge badge-crit">受限地区 ${esc(eip.country)}</span>`
            : `<span class="badge badge-ok">${esc(eip.country || "OK")}</span>`;
        const ipText = eip.ok
          ? `<div class="mono"><strong>${esc(maskIp(eip.ip))}</strong> · ${esc(eip.country)} ${esc(eip.city || "")}</div><div class="muted small">${esc(eip.isp || eip.provider)} (${eip.latency_ms} ms)</div>`
          : `<div class="small" style="color:#fda4af">${esc(eip.error || "连接失败")}</div>`;

        const epsHtml = (ch.endpoints || [])
          .map((e) => {
            const b = e.ok
              ? `<span class="badge badge-ok mono">HTTP ${e.status_code} · ${e.latency_ms}ms</span>`
              : `<span class="badge badge-crit" title="${esc(e.error)}">失败 (${esc(e.error_kind || "err")}) · ${e.latency_ms}ms</span>`;
            return `<div class="ep-row"><span>${esc(e.target_name)}</span>${b}</div>`;
          })
          .join("");

        return `
          <div class="channel-card">
            <div class="channel-head">
              <strong>${esc(ch.label)}</strong>
              ${ipBadge}
            </div>
            <div class="channel-ip">${ipText}</div>
            <div>${epsHtml}</div>
          </div>
        `;
      })
      .join("");
  }

  // ---------- Token Analytics Tab ----------
  async function loadTokens() {
    try {
      const [summary, sessResp] = await Promise.all([
        api(`/api/tokens/summary?range=${encodeURIComponent(state.tokenRange)}&app=${encodeURIComponent(state.tokenApp)}`),
        api(`/api/tokens/sessions?limit=40&app=${encodeURIComponent(state.tokenApp)}`),
      ]);
      state.lastTokenSummary = summary;
      state.lastSessions = sessResp.sessions || [];
      renderTokens(summary, state.lastSessions);
    } catch (e) {
      showToast("加载 Token 数据失败: " + e.message);
    }
  }

  function renderTokens(summary, sessions) {
    const rate = Number(summary.usd_to_cny_rate || displaySettings().usdToCny);
    const showCny = summary.show_cny !== false && displaySettings().showCny;
    const pMeta = summary.pricing_meta || {};
    const catalogInfo = pMeta.tokentracker_loaded
      ? `价格来源：本地 LiteLLM 缓存 (${pMeta.tokentracker_model_count} 模型) + 内置离线价格表 (${pMeta.builtin_model_count} 模型)`
      : `价格来源：内置离线价格表 (${pMeta.builtin_model_count || 40}+ 主流模型，无需联网)`;
    $("#token-disclaimer-bar").textContent =
      `费用按公开按量单价估算（参考汇率 1 USD = ${rate.toFixed(2)} CNY，订阅制套餐如 ChatGPT Plus/Pro 仅供参考，不代表实际扣费）；时间口径：北京时间 (UTC+8)；${catalogInfo}。`;

    const sel = $("#token-app-filter");
    const knownVals = new Set(["all", "chatgpt_codex", "antigravity"]);
    for (const row of summary.by_app || []) knownVals.add(row.app_group);
    const current = state.tokenApp;
    sel.innerHTML = Array.from(knownVals)
      .map((k) => `<option value="${esc(k)}">${k === "all" ? "全部来源" : esc(getAppMeta(k).label)}</option>`)
      .join("");
    sel.value = current;

    const t = summary.totals || {};
    const k7 = summary.kpi_7d || {};
    const k30 = summary.kpi_30d || {};
    $("#token-kpi-grid").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">当前筛选总 Token (${esc(summary.range)})</div>
        <div class="kpi-val mono">${fmtTok(t.total_tokens || 0)}</div>
        <div class="kpi-sub mono">输入 ${fmtTok(t.input_tokens)} · 缓存 ${fmtTok(t.cached_input_tokens)} · 输出 ${fmtTok(t.output_tokens)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">缓存命中率</div>
        <div class="kpi-val mono" style="color:var(--green)">${Number(t.cache_hit_rate || 0).toFixed(1)}%</div>
        <div class="kpi-sub mono">推理 Token: ${fmtTok(t.reasoning_tokens || 0)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">当前筛选参考费用</div>
        <div class="kpi-val mono" style="color:var(--accent)">${fmtDualCost(t.cost_usd || 0, t.cost_cny)}</div>
        <div class="kpi-sub mono">按量参考估算 · 记录 ${t.event_count || 0} 条</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">7 天 / 30 天累计 (UTC+8)</div>
        <div class="kpi-val mono">${fmtTok(k7.total_tokens || 0)}</div>
        <div class="kpi-sub mono">30天: ${fmtTok(k30.total_tokens || 0)} (${fmtDualCost(k30.cost_usd || 0, k30.cost_cny)})</div>
      </div>
    `;

    $("#token-chart-title").textContent =
      summary.bucket_type === "hour" ? "按小时 Token 消耗趋势 (北京时间 UTC+8)" : "按日 Token 消耗趋势 (北京时间 UTC+8)";
    renderStackedBar($("#token-trend-chart"), $("#chart-legend"), summary.series || [], summary.bucket_type);
    renderShareBars($("#token-share-chart"), summary.by_app || [], { showCny, usdToCny: rate });

    const limits = summary.codex_limits || {};
    const availableResets = (limits.codex || limits.rate_limits)?.reset_credits?.available_count;
    const resetCredits = $("#codex-quota-reset-credits");
    resetCredits.classList.toggle("hidden", !Number.isFinite(availableResets));
    resetCredits.textContent = Number.isFinite(availableResets) ? "Codex 可用重置次数 " + availableResets : "";

    const mt = $("#models-tbody");
    const models = summary.by_model || [];
    mt.innerHTML = models.length
      ? models
          .map(
            (m) => `
          <tr>
            <td class="mono">${esc(m.model)} ${m.cost_estimated ? '<span class="badge badge-muted">估</span>' : ""}</td>
            <td>${esc(getAppMeta(m.app_group).label)}</td>
            <td class="num">${fmtTok(m.input_tokens)}</td>
            <td class="num">${fmtTok(m.cached_input_tokens)}</td>
            <td class="num">${fmtTok(m.output_tokens)}</td>
            <td class="num">${fmtTok(m.reasoning_tokens)}</td>
            <td class="num"><strong>${fmtTok(m.total_tokens)}</strong></td>
            <td class="num">${fmtDualCost(m.cost_usd, m.cost_cny)}</td>
          </tr>`
          )
          .join("")
      : '<tr><td colspan="8" class="empty-cell">暂无模型统计记录</td></tr>';

    const st = $("#sessions-tbody");
    st.innerHTML = sessions.length
      ? sessions
          .map((s, idx) => {
            const title = state.privacyMode
              ? `[隐私模式已隐藏会话 #${idx + 1}]`
              : (s.session_title || s.session_id || "").slice(0, 64);
            return `
          <tr>
            <td title="${state.privacyMode ? "隐私模式已开启" : esc(s.session_id)}">${esc(title)}</td>
            <td>${esc(getAppMeta(s.app_group).label)}</td>
            <td class="mono small">${esc((s.models || "").slice(0, 42))}</td>
            <td class="num">${s.turns}</td>
            <td class="num"><strong>${fmtTok(s.total_tokens)}</strong></td>
            <td class="num">${fmtDualCost(s.cost_usd, s.cost_cny)}</td>
            <td class="mono small muted">${fmtTime(s.last_at)}</td>
          </tr>`;
          })
          .join("")
      : '<tr><td colspan="7" class="empty-cell">暂无会话记录</td></tr>';
  }

  function downloadCsv(kind) {
    const url = `/api/tokens/export?kind=${encodeURIComponent(kind)}&range=${encodeURIComponent(state.tokenRange)}&app=${encodeURIComponent(state.tokenApp)}`;
    const a = document.createElement("a");
    a.href = url;
    document.body.appendChild(a);
    a.click();
    a.remove();
    const names = { models: "模型汇总", daily: "按日趋势", sessions: "会话明细" };
    showToast(`正在导出 ${names[kind] || kind} CSV（UTF-8 BOM，Excel 可直接打开）`);
  }

  $("#btn-export-csv-models").addEventListener("click", () => downloadCsv("models"));
  $("#btn-export-csv-daily").addEventListener("click", () => downloadCsv("daily"));
  $("#btn-export-csv-sessions").addEventListener("click", () => downloadCsv("sessions"));

  // ---------- History & Alerts Tab ----------
  async function loadHistory() {
    try {
      const [netHist, alertsResp] = await Promise.all([
        api(`/api/network/history?days=${state.historyDays}`),
        api("/api/alerts?limit=120"),
      ]);
      state.lastHistory = { netHist, alertsResp };
      renderHistory(netHist, alertsResp);
    } catch (e) {
      showToast("加载历史失败: " + e.message);
    }
  }

  function renderHistory(netHist, alertsResp) {
    const epTb = $("#endpoint-stats-tbody");
    const epStats = netHist.endpoint_stats || [];
    epTb.innerHTML = epStats.length
      ? epStats
          .map((s) => {
            const rate = Number(s.success_rate || 0);
            const rBadge = rate >= 95 ? "badge-ok" : rate >= 80 ? "badge-warn" : "badge-crit";
            return `
              <tr>
                <td class="mono">${esc(s.channel)}</td>
                <td>${esc(s.target_name)}</td>
                <td class="num"><span class="badge ${rBadge} mono">${rate.toFixed(1)}%</span></td>
                <td class="num">${s.ok_checks || 0} / ${s.total_checks || 0}</td>
                <td class="num">${s.avg_latency_ms != null ? `${s.avg_latency_ms} ms` : "--"}</td>
                <td class="num">${s.max_latency_ms != null ? `${s.max_latency_ms} ms` : "--"}</td>
                <td class="mono small muted">${fmtTime(s.last_ts)}</td>
              </tr>`;
          })
          .join("")
      : '<tr><td colspan="7" class="empty-cell">暂无端点探活统计记录</td></tr>';

    const ipTb = $("#ip-history-tbody");
    const events = netHist.exit_ip_events || [];
    ipTb.innerHTML = events.length
      ? events
          .map(
            (ev) => `
          <tr>
            <td class="mono small">${fmtTime(ev.ts)}</td>
            <td class="mono">${esc(ev.channel)}</td>
            <td class="mono">${ev.old_ip ? `${esc(maskIp(ev.old_ip))} (${esc(ev.old_country || "?")})` : '<span class="muted">首次记录</span>'}</td>
            <td class="mono"><strong>${esc(maskIp(ev.new_ip))}</strong> (${esc(ev.new_country || "?")})</td>
            <td class="small">${esc([ev.city, ev.isp].filter(Boolean).join(" · ") || "--")}</td>
            <td>${ev.is_risky ? '<span class="badge badge-crit">受限地区</span>' : '<span class="badge badge-ok">正常</span>'}</td>
          </tr>`
          )
          .join("")
      : '<tr><td colspan="6" class="empty-cell">暂无出口 IP 变更记录</td></tr>';

    const alTb = $("#alert-history-tbody");
    const history = alertsResp.history || [];
    alTb.innerHTML = history.length
      ? history
          .map((a) => {
            const cls = a.severity === "critical" ? "badge-crit" : a.severity === "warning" ? "badge-warn" : "badge-info";
            let st;
            if (!a.resolved_at) {
              st = '<span class="badge badge-warn">活跃中</span>';
            } else if (Math.abs(Number(a.resolved_at) - Number(a.ts)) < 1) {
              st = '<span class="badge badge-info">事件通知</span>';
            } else {
              st = `<span class="badge badge-ok">已恢复 ${fmtTime(a.resolved_at)}</span>`;
            }
            return `
              <tr>
                <td class="mono small">${fmtTime(a.ts)}</td>
                <td><span class="badge ${cls}">${esc(a.severity)}</span></td>
                <td class="mono small">${esc(a.category)}</td>
                <td><strong>${esc(maskDiagnosticText(a.title))}</strong></td>
                <td class="small">${esc(maskDiagnosticText(a.detail))}</td>
                <td>${st}</td>
              </tr>`;
          })
          .join("")
      : '<tr><td colspan="6" class="empty-cell">暂无历史告警</td></tr>';
  }

  // ---------- Settings Tab ----------
  function renderDiscoveredRelays(relays) {
    const box = $("#discovered-relays-box");
    if (!box) return;
    if (!relays || !relays.length) {
      box.textContent = "未检测到环境变量中的 OPENAI_BASE_URL / ANTHROPIC_BASE_URL";
      return;
    }
    box.innerHTML = relays
      .map((r) => `<div><span class="badge badge-info">${esc(r.name)}</span> <span class="mono">${esc(r.url)}</span></div>`)
      .join("");
  }

  async function loadSettings() {
    try {
      const cfg = await api("/api/config");
      state.config = cfg;
      setupPrivacyPreference(cfg);
      renderSettingsForm(cfg);
    } catch (e) {
      showToast("加载配置失败: " + e.message);
    }
  }

  function renderSettingsForm(cfg, opts = {}) {
    const preserveFocused = !!opts.preserveFocused;
    const active = document.activeElement;
    const setInputValue = (sel, val) => {
      const el = $(sel);
      if (!el) return;
      if (preserveFocused && el === active) return;
      el.value = val;
    };

    setInputValue("#cfg-network-mode", cfg.network_mode || "overseas_proxy");

    // Custom relay endpoints
    const relList = $("#relay-endpoints-list");
    const relays = (cfg.probes && cfg.probes.relay_endpoints) || [];
    relList.innerHTML = relays.length
      ? relays
          .map(
            (ep, idx) => `
        <div class="settings-app-item">
          <div>
            <strong>${esc(ep.name)}</strong>
            <div class="muted small mono">${esc(ep.url)}</div>
          </div>
          <button class="btn btn-danger btn-sm" data-del-relay="${idx}">删除</button>
        </div>`
          )
          .join("")
      : '<div class="muted small">暂未添加自定义中转端点。</div>';

    relList.querySelectorAll("[data-del-relay]").forEach((btn) => {
      btn.addEventListener("click", () => {
        cfg.probes.relay_endpoints.splice(Number(btn.dataset.delRelay), 1);
        renderSettingsForm(cfg);
        saveSettingsNow("已删除中转端点并保存", { explicit: true });
      });
    });

    // Display & privacy
    const disp = cfg.display || {};
    const priv = cfg.privacy || {};
    setInputValue("#cfg-cny-rate", disp.usd_to_cny_rate ?? 7.25);
    setInputValue("#cfg-timezone", disp.timezone || "Asia/Shanghai");
    $("#cfg-show-cny").checked = disp.show_cny !== false;
    $("#cfg-peb-scan").checked = priv.enable_peb_env_scan !== false;
    $("#cfg-privacy-default").checked = !!priv.privacy_mode_default;

    // Apps list
    const list = $("#settings-apps-list");
    list.innerHTML = (cfg.apps || [])
      .map(
        (a, idx) => `
        <div class="settings-app-item">
          <div>
            <span class="legend-swatch" style="display:inline-block;background:${esc(a.color)};margin-right:6px"></span>
            <strong>${esc(a.name)}</strong>
            ${a.builtin ? '<span class="badge badge-muted">内置</span>' : ""}
            ${supportLevelBadge(a.support_level)}
            <div class="muted small mono">${esc((a.process_names || []).join(", "))}</div>
          </div>
          ${a.builtin ? "" : `<button class="btn btn-danger btn-sm" data-del-app="${idx}">删除</button>`}
        </div>`
      )
      .join("");

    list.querySelectorAll("[data-del-app]").forEach((btn) => {
      btn.addEventListener("click", () => {
        cfg.apps.splice(Number(btn.dataset.delApp), 1);
        renderSettingsForm(cfg);
        saveSettingsNow("已删除应用并保存", { explicit: true });
      });
    });

    setInputValue("#cfg-restricted-countries", (cfg.alerts.restricted_countries || []).join(", "));
    setInputValue("#cfg-daily-tokens", cfg.alerts.daily_token_threshold);
    setInputValue("#cfg-daily-cost", cfg.alerts.daily_cost_threshold_usd);
    $("#cfg-tray-notify").checked = !!cfg.alerts.enable_tray_notifications;
    $("#cfg-codex-quota-tray-notify").checked = !!cfg.alerts.enable_codex_quota_tray_notifications;
    $("#cfg-alert-multi").checked = !!cfg.alerts.alert_on_multi_proxy;
    $("#cfg-alert-ip").checked = !!cfg.alerts.alert_on_exit_ip_change;
    $("#cfg-include-tt").checked = !!cfg.tokens.include_tokentracker;

    // Mihomo safe secret handling (never echoes plaintext)
    $("#cfg-mihomo-auto").checked = !!cfg.mihomo.auto_discover;
    setInputValue("#cfg-mihomo-url", cfg.mihomo.controller_url || "");
    if (!preserveFocused || $("#cfg-mihomo-secret") !== active || opts.clearSecretInput) {
      $("#cfg-mihomo-secret").value = "";
    }
    const secConfigured = !!cfg.mihomo.secret_configured;
    const secBadge = $("#mihomo-secret-badge");
    secBadge.textContent = secConfigured ? "已加密保存 (DPAPI)" : "未配置密钥";
    secBadge.className = secConfigured ? "badge badge-ok" : "badge badge-muted";
    $("#btn-clear-secret").classList.toggle("hidden", !secConfigured);
    $("#cfg-mihomo-secret").placeholder = secConfigured
      ? "已加密保存，留空保持不变；输入新值则覆盖"
      : "留空表示无密钥";

    const stBtn = $("#btn-toggle-startup");
    stBtn.textContent = cfg.startup_enabled ? "已开启（点击关闭）" : "未开启（点击开启）";

    $("#about-version").textContent = "v" + (cfg.version || "1.0.0");
    $("#about-data-dir").textContent = cfg.data_dir || "--";
    if (state.snapshot && state.snapshot.proxy_audit) {
      renderDiscoveredRelays(state.snapshot.proxy_audit.discovered_relays || []);
    }
  }

  let autoSaveTimer = null;
  let settingsEditSeq = 0;
  function _isIncompleteNumericInput(el) {
    if (!el || el.type !== "number") return false;
    const raw = String(el.value ?? "").trim();
    return raw === "" || raw.endsWith(".");
  }

  function scheduleAutoSave(event) {
    if (!state.config) return;
    settingsEditSeq += 1;
    clearTimeout(autoSaveTimer);
    const target = event && event.target;
    if (_isIncompleteNumericInput(target)) {
      $("#save-config-msg").textContent = "等待输入完整数字...";
      return;
    }
    $("#save-config-msg").textContent = "等待保存...";
    autoSaveTimer = setTimeout(() => saveSettingsNow(undefined, { explicit: false }), 800);
  }

  async function saveSettingsNow(toastText, extraOpts = {}) {
    if (!state.config) return;
    clearTimeout(autoSaveTimer);
    const explicit = !!extraOpts.explicit;
    const mySeq = settingsEditSeq;
    const cfg = structuredClone(state.config);

    cfg.network_mode = $("#cfg-network-mode").value || "overseas_proxy";
    cfg.display = cfg.display || {};
    const rawRateStr = String($("#cfg-cny-rate").value ?? "").trim();
    const rawRate = Number(rawRateStr);
    if (rawRateStr !== "" && Number.isFinite(rawRate) && rawRate > 0) {
      cfg.display.usd_to_cny_rate = rawRate;
    } else if (explicit) {
      cfg.display.usd_to_cny_rate = cfg.display.usd_to_cny_rate || 7.25;
    }
    cfg.display.show_cny = $("#cfg-show-cny").checked;
    cfg.privacy = cfg.privacy || {};
    cfg.privacy.enable_peb_env_scan = $("#cfg-peb-scan").checked;
    cfg.privacy.privacy_mode_default = $("#cfg-privacy-default").checked;

    cfg.alerts.restricted_countries = $("#cfg-restricted-countries")
      .value.split(",")
      .map((s) => s.trim().toUpperCase())
      .filter(Boolean);

    const rawTokStr = String($("#cfg-daily-tokens").value ?? "").trim();
    const rawCostStr = String($("#cfg-daily-cost").value ?? "").trim();
    if (rawTokStr !== "") {
      const rawTok = Number(rawTokStr);
      if (Number.isFinite(rawTok) && rawTok >= 0) {
        cfg.alerts.daily_token_threshold = Math.round(rawTok);
      }
    } else if (explicit) {
      cfg.alerts.daily_token_threshold = 0;
    }
    if (rawCostStr !== "") {
      const rawCost = Number(rawCostStr);
      if (Number.isFinite(rawCost) && rawCost >= 0) {
        cfg.alerts.daily_cost_threshold_usd = rawCost;
      }
    } else if (explicit) {
      cfg.alerts.daily_cost_threshold_usd = 0;
    }

    cfg.alerts.enable_tray_notifications = $("#cfg-tray-notify").checked;
    cfg.alerts.enable_codex_quota_tray_notifications = $("#cfg-codex-quota-tray-notify").checked;
    cfg.alerts.alert_on_multi_proxy = $("#cfg-alert-multi").checked;
    cfg.alerts.alert_on_exit_ip_change = $("#cfg-alert-ip").checked;
    cfg.tokens.include_tokentracker = $("#cfg-include-tt").checked;
    cfg.mihomo.auto_discover = $("#cfg-mihomo-auto").checked;
    cfg.mihomo.controller_url = $("#cfg-mihomo-url").value.trim();

    const secretInputVal = $("#cfg-mihomo-secret").value.trim();
    if (extraOpts.clearSecret) {
      cfg.mihomo.secret = "";
      cfg.mihomo.clear_secret = true;
    } else {
      cfg.mihomo.secret = secretInputVal;
    }

    $("#save-config-msg").textContent = "正在保存...";
    try {
      const saved = await api("/api/config", { method: "PUT", body: JSON.stringify(cfg) });
      // Ignore stale responses if user kept typing while request was in flight
      if (mySeq !== settingsEditSeq) {
        return;
      }
      state.config = saved;
      renderSettingsForm(saved, {
        preserveFocused: !explicit,
        clearSecretInput: !!(extraOpts.clearSecret || secretInputVal),
      });
      $("#save-config-msg").textContent =
        "已自动保存 " + new Date().toLocaleTimeString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
      if (toastText) showToast(toastText);
    } catch (e) {
      if (mySeq !== settingsEditSeq) return;
      $("#save-config-msg").textContent = "保存失败";
      showToast("保存失败: " + e.message);
    }
  }

  $("#add-relay-form").addEventListener("submit", (e) => {
    e.preventDefault();
    if (!state.config) return;
    const name = $("#new-relay-name").value.trim();
    const url = $("#new-relay-url").value.trim();
    if (!name || !url) return;
    state.config.probes = state.config.probes || {};
    state.config.probes.relay_endpoints = state.config.probes.relay_endpoints || [];
    state.config.probes.relay_endpoints.push({
      id: "relay_" + Math.floor(Math.random() * 100000),
      name,
      url,
      expected_statuses: [200, 301, 302, 400, 401, 403, 404, 405],
    });
    $("#new-relay-name").value = "";
    $("#new-relay-url").value = "";
    renderSettingsForm(state.config);
    saveSettingsNow("已添加自定义中转端点并保存");
  });

  $("#add-app-form").addEventListener("submit", (e) => {
    e.preventDefault();
    if (!state.config) return;
    const name = $("#new-app-name").value.trim();
    const procs = $("#new-app-procs")
      .value.split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const color = $("#new-app-color").value || "#38bdf8";
    if (!name || !procs.length) return;
    const id = "custom_" + name.toLowerCase().replace(/[^a-z0-9]+/g, "_") + "_" + Math.floor(Math.random() * 1000);
    state.config.apps.push({
      id,
      name,
      category: "ai",
      color,
      process_names: procs,
      msix_package: null,
      msix_app_id: null,
      support_level: "network_only",
      builtin: false,
    });
    $("#new-app-name").value = "";
    $("#new-app-procs").value = "";
    renderSettingsForm(state.config);
    saveSettingsNow("已添加应用并自动保存");
  });

  $("#btn-clear-secret").addEventListener("click", () => {
    saveSettingsNow("已清除保存的 Controller Secret", { clearSecret: true });
  });

  $("#btn-show-onboarding").addEventListener("click", async () => {
    if (!state.config) return;
    state.config.display.onboarding_completed = false;
    await saveSettingsNow("已恢复新手模式引导，请切换到总览页查看");
  });

  $("#btn-save-config").addEventListener("click", () => saveSettingsNow("配置已保存并生效", { explicit: true }));

  [
    "#cfg-cny-rate",
    "#cfg-restricted-countries",
    "#cfg-daily-tokens",
    "#cfg-daily-cost",
    "#cfg-mihomo-url",
    "#cfg-mihomo-secret",
  ].forEach((sel) => {
    const el = $(sel);
    el.addEventListener("input", scheduleAutoSave);
    el.addEventListener("change", () => saveSettingsNow(undefined, { explicit: true }));
    el.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        saveSettingsNow("配置已保存并生效", { explicit: true });
      }
    });
  });

  [
    "#cfg-network-mode",
    "#cfg-show-cny",
    "#cfg-peb-scan",
    "#cfg-privacy-default",
    "#cfg-tray-notify",
    "#cfg-codex-quota-tray-notify",
    "#cfg-alert-multi",
    "#cfg-alert-ip",
    "#cfg-include-tt",
    "#cfg-mihomo-auto",
  ].forEach((sel) => {
    $(sel).addEventListener("change", () => saveSettingsNow());
  });

  // ---------- Self-Managed Startup Toggle (never writes external configs) ----------
  $("#btn-toggle-startup").addEventListener("click", () => {
    const currentlyOn = !!(state.config && state.config.startup_enabled);
    const nextState = !currentlyOn;
    openConfirmModal(
      nextState ? "确认开启 Windows 开机自启" : "确认关闭 Windows 开机自启",
      nextState
        ? "将在当前用户 Startup 文件夹创建 AI-Net-Token-Monitor.lnk 快捷方式，下次登录 Windows 时无黑框启动到系统托盘（不修改任何代理或第三方应用配置）。"
        : "将移除 Startup 文件夹中的 AI-Net-Token-Monitor.lnk 快捷方式。",
      "",
      async () => {
        const res = await api("/api/actions/toggle-startup", {
          method: "POST",
          body: JSON.stringify({ enabled: nextState, confirm: true }),
        });
        if (state.config) {
          state.config.startup_enabled = !!res.enabled;
          renderSettingsForm(state.config);
        }
        showToast(res.message || "已更新开机自启状态");
      }
    );
  });

  $("#btn-probe-now").addEventListener("click", async () => {
    const btn = $("#btn-probe-now");
    btn.disabled = true;
    btn.textContent = "探测中...";
    // Keep the previous conclusion visible and only add a "探测中" flag.
    state.probeInFlight = true;
    safeRender("network-summary", renderNetworkSummary);
    try {
      await api("/api/actions/probe-now", { method: "POST" });
      setLocalLink(true);
      showToast("已完成最新出口 IP、端点连通性与只读代理审计");
      await refreshSnapshotHttp();
    } catch (e) {
      showToast("探测失败: " + e.message);
    } finally {
      state.probeInFlight = false;
      safeRender("network-summary", renderNetworkSummary);
      btn.disabled = false;
      btn.textContent = "立即探测";
    }
  });

  $("#btn-refresh-codex-quota").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    button.textContent = "读取中…";
    try {
      const res = await api("/api/actions/refresh-codex-quota", { method: "POST", body: "{}" });
      setLocalLink(true);
      ingestSnapshot(await api("/api/snapshot"));
      if (res && res.live_status === "current") {
        showToast("已实时刷新 Codex 订阅额度");
      } else {
        showToast("已同步本地 Codex 额度记录（官方 CLI 暂不可用）");
      }
    } catch (error) {
      showToast("额度读取失败：" + error.message);
    } finally {
      button.disabled = false;
      button.textContent = "立即刷新";
    }
  });

  $("#antigravity-quota-content").addEventListener("click", async (event) => {
    const btn = event.target.closest("[data-refresh-agy-quota]");
    if (!btn || state.agyQuotaRefreshing) return;
    state.agyQuotaRefreshing = true;
    safeRender("antigravity-quota", () => renderAntigravityQuota(state.snapshot?.antigravity_quota));
    try {
      const res = await api("/api/actions/refresh-antigravity-quota", { method: "POST" });
      setLocalLink(true);
      ingestSnapshot(await api("/api/snapshot"));
      const st = res?.antigravity_quota?.status;
      const newEmail = res?.antigravity_quota?.observation?.account_email;
      if (st === "current") {
        if (res?.account_switched && newEmail) {
          showToast(`已检测到反重力换号（${maskEmail(newEmail)}），额度与速率已自动更新`);
        } else {
          showToast("已刷新反重力订阅额度");
        }
      } else if (st === "cli_missing") {
        showToast("未检测到 Antigravity CLI（agy.exe）");
      } else {
        showToast("反重力额度读取失败（CLI 超时或暂不可用），20 秒后将自动重试");
      }
    } catch (error) {
      showToast("反重力额度读取失败：" + error.message);
    } finally {
      state.agyQuotaRefreshing = false;
      safeRender("antigravity-quota", () => renderAntigravityQuota(state.snapshot?.antigravity_quota));
    }
  });

  $("#btn-refresh-tokens").addEventListener("click", async () => {
    try {
      await api("/api/actions/refresh-tokens", { method: "POST", body: JSON.stringify({ full_rescan: false }) });
      await loadTokens();
      showToast("已完成增量 Token 刷新");
    } catch (e) {
      showToast("刷新失败: " + e.message);
    }
  });

  $("#btn-rescan-tokens").addEventListener("click", async () => {
    try {
      await api("/api/actions/refresh-tokens", { method: "POST", body: JSON.stringify({ full_rescan: true }) });
      await loadTokens();
      showToast("已完成全量 Token 重扫");
    } catch (e) {
      showToast("重扫失败: " + e.message);
    }
  });

  // Gentle auto-refresh for Token tab while open (every 30s)
  setInterval(() => {
    if (state.activeTab === "tokens" && !document.hidden) {
      loadTokens();
    }
  }, 30000);

  $("#conn-app-filter").addEventListener("change", () => state.snapshot && renderConnections(state.snapshot.apps || []));
  $("#conn-hide-loopback").addEventListener("change", () => state.snapshot && renderConnections(state.snapshot.apps || []));

  $$("#token-range-group .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.tokenRange = btn.dataset.range;
      $$("#token-range-group .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      loadTokens();
    });
  });
  $("#token-app-filter").addEventListener("change", (e) => {
    state.tokenApp = e.target.value;
    loadTokens();
  });

  $$("#history-days-group .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.historyDays = Number(btn.dataset.days || 7);
      $$("#history-days-group .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      loadHistory();
    });
  });
  $("#btn-reload-history").addEventListener("click", loadHistory);

  // ---------- Local service link: WebSocket push + HTTP fallback ----------
  // These only describe browser ↔ local monitor connectivity, never the internet status.
  function updateLinkBadge() {
    const b = $("#ws-badge");
    if (state.localReachable === false) {
      b.className = "badge badge-crit";
      b.textContent = "本地服务断开";
    } else if (state.wsOpen) {
      b.className = "badge badge-ok";
      b.textContent = "推送已连接";
    } else if (state.localReachable === true) {
      b.className = "badge badge-warn";
      b.textContent = "推送重连中";
    } else {
      b.className = "badge badge-muted";
      b.textContent = "连接中";
    }
  }

  function setLocalLink(ok) {
    const changed = state.localReachable !== ok;
    state.localReachable = ok;
    $("#local-link-banner").classList.toggle("hidden", ok);
    updateLinkBadge();
    if (changed) {
      safeRender("network-summary", renderNetworkSummary);
      safeRender("gemini-web", renderGeminiWeb);
      if (state.snapshot) {
        safeRender("codex-quota", () => renderCodexQuota(state.snapshot.codex_quota));
        safeRender("antigravity-quota", () => renderAntigravityQuota(state.snapshot.antigravity_quota));
      }
    }
  }

  async function refreshSnapshotHttp() {
    state.lastHttpAttempt = Date.now();
    try {
      const snap = await api("/api/snapshot");
      setLocalLink(true);
      ingestSnapshot(snap);
      return true;
    } catch (_) {
      if (!state.wsOpen) setLocalLink(false);
      return false;
    }
  }

  function connectWS() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    let ws;
    try {
      ws = new WebSocket(`${proto}//${location.host}/ws/live`);
    } catch (_) {
      setTimeout(connectWS, 3000);
      return;
    }
    state.ws = ws;
    ws.onopen = () => {
      state.wsOpen = true;
      setLocalLink(true);
    };
    ws.onmessage = (ev) => {
      let snap;
      try {
        snap = JSON.parse(ev.data);
      } catch (_) {
        return;
      }
      setLocalLink(true);
      ingestSnapshot(snap);
    };
    ws.onclose = () => {
      state.wsOpen = false;
      updateLinkBadge();
      // Push dropped: check the local HTTP API before deciding the service is down; keep cached data either way.
      if (Date.now() - state.lastHttpAttempt > 8000) refreshSnapshotHttp();
      setTimeout(connectWS, 3000);
    };
    ws.onerror = () => ws.close();
  }

  // Re-evaluate time-based states (probe freshness, expired reset times) without new data.
  setInterval(() => {
    if (document.hidden) return;
    safeRender("network-summary", renderNetworkSummary);
    safeRender("gemini-web", renderGeminiWeb);
    if (state.snapshot) {
      safeRender("codex-quota", () => renderCodexQuota(state.snapshot.codex_quota));
      safeRender("antigravity-quota", () => renderAntigravityQuota(state.snapshot.antigravity_quota));
    }
    if (!state.wsOpen && Date.now() - state.lastHttpAttempt > 15000) refreshSnapshotHttp();
    if (state.activeTab === "overview") refreshOverviewAlerts();
  }, 30000);

  // Initial bootstrap: use the protected display until the user's preference loads.
  if (window.MonitorProjects) {
    window.MonitorProjects.init({
      api,
      showToast,
      activateTab,
      isPrivacyMode: () => !!state.privacyMode,
      onConfigUpdated: () => {
        api("/api/config")
          .then((c) => {
            state.config = c;
            if (state.activeTab === "settings") renderSettingsForm(c);
          })
          .catch(() => {});
      },
    });
  }
  updatePrivacyButton();
  safeRender("network-summary", renderNetworkSummary);
  api("/api/config")
    .then((cfg) => {
      state.config = cfg;
      setupPrivacyPreference(cfg);
      safeRender("network-summary", renderNetworkSummary);
    })
    .catch(() => {});
  refreshSnapshotHttp();
  refreshOverviewAlerts();
  connectWS();
})();

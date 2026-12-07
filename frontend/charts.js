/* Zero-CDN local SVG stacked bar chart & app share breakdown (V1.0 Beijing Time & USD/CNY) */
window.MonitorCharts = (() => {
  const APP_META = {
    chatgpt_codex: { label: "ChatGPT / Codex", color: "#10b981" },
    antigravity: { label: "反重力 (Antigravity)", color: "#6366f1" },
    "tt:opencode": { label: "OpenCode", color: "#38bdf8" },
    "tt:codebuddy": { label: "CodeBuddy", color: "#f59e0b" },
    "tt:workbuddy": { label: "WorkBuddy", color: "#ec4899" },
    "tt:pi-longcat": { label: "Pi-LongCat", color: "#a855f7" },
  };

  function getAppMeta(key) {
    if (APP_META[key]) return APP_META[key];
    const clean = key && key.startsWith("tt:") ? key.slice(3) : (key || "other");
    return { label: clean, color: "#94a3b8" };
  }

  function fmtTok(n) {
    n = Number(n || 0);
    if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
    return String(Math.round(n));
  }

  function renderStackedBar(container, legendContainer, series, bucketType) {
    container.innerHTML = "";
    legendContainer.innerHTML = "";
    if (!series || series.length === 0) {
      container.innerHTML = '<div class="empty-cell">当前时间范围暂无 Token 消耗记录</div>';
      return;
    }

    const bucketMap = new Map();
    const appSet = new Set();
    for (const row of series) {
      appSet.add(row.app_group);
      if (!bucketMap.has(row.bucket)) bucketMap.set(row.bucket, {});
      bucketMap.get(row.bucket)[row.app_group] =
        (bucketMap.get(row.bucket)[row.app_group] || 0) + Number(row.total_tokens || 0);
    }

    const buckets = Array.from(bucketMap.keys()).sort();
    const apps = Array.from(appSet);

    for (const a of apps) {
      const m = getAppMeta(a);
      const item = document.createElement("span");
      item.className = "legend-item";
      item.innerHTML = `<span class="legend-swatch" style="background:${m.color}"></span>${m.label}`;
      legendContainer.appendChild(item);
    }

    const totals = buckets.map((b) => Object.values(bucketMap.get(b)).reduce((s, v) => s + v, 0));
    const maxVal = Math.max(...totals, 1);

    const W = Math.max(container.clientWidth || 640, 460);
    const H = 240;
    const pad = { top: 18, right: 16, bottom: 34, left: 54 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;

    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.setAttribute("width", "100%");
    svg.setAttribute("height", String(H));

    for (let i = 0; i <= 4; i++) {
      const frac = i / 4;
      const y = pad.top + plotH * (1 - frac);
      const line = document.createElementNS(svgNS, "line");
      line.setAttribute("x1", String(pad.left));
      line.setAttribute("x2", String(W - pad.right));
      line.setAttribute("y1", String(y));
      line.setAttribute("y2", String(y));
      line.setAttribute("stroke", "rgba(148,163,184,0.14)");
      line.setAttribute("stroke-dasharray", i === 0 ? "" : "3 3");
      svg.appendChild(line);

      const lbl = document.createElementNS(svgNS, "text");
      lbl.setAttribute("x", String(pad.left - 8));
      lbl.setAttribute("y", String(y + 4));
      lbl.setAttribute("text-anchor", "end");
      lbl.setAttribute("fill", "#94a3b8");
      lbl.setAttribute("font-size", "11");
      lbl.setAttribute("font-family", "Consolas, monospace");
      lbl.textContent = fmtTok(maxVal * frac);
      svg.appendChild(lbl);
    }

    const tooltip = document.createElement("div");
    tooltip.className = "chart-tooltip hidden";
    container.appendChild(tooltip);

    const slotW = plotW / Math.max(buckets.length, 1);
    const barW = Math.max(6, Math.min(34, slotW * 0.65));
    const labelStep = Math.max(1, Math.ceil(buckets.length / 8));

    buckets.forEach((b, idx) => {
      const xCenter = pad.left + slotW * (idx + 0.5);
      const xBar = xCenter - barW / 2;
      const appVals = bucketMap.get(b);
      let yCursor = pad.top + plotH;

      for (const a of apps) {
        const v = appVals[a] || 0;
        if (v <= 0) continue;
        const h = Math.max(2, (v / maxVal) * plotH);
        yCursor -= h;
        const rect = document.createElementNS(svgNS, "rect");
        rect.setAttribute("x", String(xBar));
        rect.setAttribute("y", String(yCursor));
        rect.setAttribute("width", String(barW));
        rect.setAttribute("height", String(h));
        rect.setAttribute("rx", "2");
        rect.setAttribute("fill", getAppMeta(a).color);
        svg.appendChild(rect);
      }

      const hit = document.createElementNS(svgNS, "rect");
      hit.setAttribute("x", String(pad.left + slotW * idx));
      hit.setAttribute("y", String(pad.top));
      hit.setAttribute("width", String(slotW));
      hit.setAttribute("height", String(plotH));
      hit.setAttribute("fill", "transparent");
      hit.style.cursor = "pointer";
      hit.addEventListener("mouseenter", () => {
        const totalB = totals[idx];
        const rowsHtml = apps
          .filter((a) => (appVals[a] || 0) > 0)
          .map((a) => {
            const m = getAppMeta(a);
            return `<div style="display:flex;justify-content:space-between;gap:12px"><span><span class="legend-swatch" style="display:inline-block;background:${m.color};margin-right:5px"></span>${m.label}</span><span class="mono">${fmtTok(appVals[a])}</span></div>`;
          })
          .join("");
        tooltip.innerHTML = `<div class="mono" style="font-weight:600;margin-bottom:4px">${b} (UTC+8)</div>${rowsHtml}<div style="border-top:1px solid rgba(148,163,184,0.2);margin-top:4px;padding-top:4px;display:flex;justify-content:space-between"><span>合计</span><strong class="mono">${fmtTok(totalB)}</strong></div>`;
        tooltip.classList.remove("hidden");
        const leftPos = Math.min(Math.max(xCenter - 80, 8), W - 210);
        tooltip.style.left = leftPos + "px";
        tooltip.style.top = "10px";
      });
      hit.addEventListener("mouseleave", () => tooltip.classList.add("hidden"));
      svg.appendChild(hit);

      if (idx % labelStep === 0 || idx === buckets.length - 1) {
        const xl = document.createElementNS(svgNS, "text");
        xl.setAttribute("x", String(xCenter));
        xl.setAttribute("y", String(H - 10));
        xl.setAttribute("text-anchor", "middle");
        xl.setAttribute("fill", "#94a3b8");
        xl.setAttribute("font-size", "11");
        xl.setAttribute("font-family", "Consolas, monospace");
        xl.textContent = bucketType === "hour" ? b.slice(11, 16) : b.slice(5);
        svg.appendChild(xl);
      }
    });

    container.appendChild(svg);
  }

  function renderShareBars(container, byApp, opts = {}) {
    container.innerHTML = "";
    if (!byApp || byApp.length === 0) {
      container.innerHTML = '<div class="empty-cell">暂无数据</div>';
      return;
    }
    const showCny = opts.showCny !== false;
    const rate = Number(opts.usdToCny || 7.25);
    const grand = byApp.reduce((s, r) => s + Number(r.total_tokens || 0), 0) || 1;
    for (const row of byApp) {
      const meta = getAppMeta(row.app_group);
      const pct = ((Number(row.total_tokens || 0) / grand) * 100).toFixed(1);
      const usd = Number(row.cost_usd || 0);
      const cny = row.cost_cny != null ? Number(row.cost_cny) : usd * rate;
      const costText = showCny ? `$${usd.toFixed(2)} / ¥${cny.toFixed(2)}` : `$${usd.toFixed(2)}`;
      const div = document.createElement("div");
      div.className = "share-row";
      div.innerHTML = `
        <div class="share-row-head">
          <span>${meta.label}</span>
          <span class="mono">${fmtTok(row.total_tokens)} (${pct}%) · ${costText}</span>
        </div>
        <div class="share-bar-bg">
          <div class="share-bar-fill" style="width:${pct}%;background:${meta.color}"></div>
        </div>
      `;
      container.appendChild(div);
    }
  }

  return { renderStackedBar, renderShareBars, getAppMeta, fmtTok };
})();

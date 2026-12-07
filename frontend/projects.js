/* Project Tracker & Resume Portfolio UI controller (offline zero-CDN). */
window.MonitorProjects = (() => {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const pState = {
    data: null, // { projects, candidates, ignored_paths, scan_roots, counts }
    filter: "all",
    userPickedFilter: false,
    search: "",
    editingId: null,
    editingDetectedStack: [],
    editingDetectedRemote: "",
    ctx: null, // injected from app.js
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function isPrivacy() {
    return !!(pState.ctx && pState.ctx.isPrivacyMode());
  }

  function maskPath(raw) {
    const s = String(raw || "").trim();
    if (!s) return "";
    if (!isPrivacy()) return s;
    const parts = s.replace(/\//g, "\\").split("\\").filter(Boolean);
    const leaf = parts[parts.length - 1] || "workspace";
    return `***\\${leaf}`;
  }

  function fmtDateShort(ts) {
    if (!ts) return "--";
    const d = new Date(Number(ts) * 1000);
    try {
      return d.toLocaleDateString("zh-CN", {
        timeZone: "Asia/Shanghai",
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
      });
    } catch (_) {
      return d.toISOString().slice(0, 10);
    }
  }

  function fmtPeriod(p) {
    const s = (p.start_date || "").replace("-", ".");
    const e = (p.end_date || "").replace("-", ".");
    if (s && e) return `${s} - ${e}`;
    if (s) return p.status === "active" ? `${s} - 至今` : s;
    if (e) return e;
    return p.status === "active" ? "进行中" : "未填起止时间";
  }

  function statusMeta(status) {
    if (status === "active") return { label: "正在执行", cls: "badge-ok" };
    if (status === "completed") return { label: "过往项目", cls: "badge-info" };
    return { label: "已暂停", cls: "badge-muted" };
  }

  function sourceLabel(src) {
    if (src === "codex") return "Codex";
    if (src === "antigravity") return "反重力";
    if (src === "local_scan") return "本地扫描";
    return src;
  }

  function toast(msg) {
    if (pState.ctx && pState.ctx.showToast) pState.ctx.showToast(msg);
  }

  async function api(url, opts = {}) {
    if (pState.ctx && pState.ctx.api) return pState.ctx.api(url, opts);
    const r = await fetch(url, { headers: { "Content-Type": "application/json" }, ...opts });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
    return d;
  }

  async function copyResumeText(text, projName) {
    try {
      await navigator.clipboard.writeText(text);
      toast(`已复制「${projName}」的简历段落（可直接粘贴到文档 / LaTeX）`);
    } catch (_) {
      toast("复制失败，请打开项目详情手动复制");
    }
  }

  // ---------- Overview Compact Strip ----------
  function renderOverviewBrief(brief) {
    const grid = $("#overview-projects-grid");
    const countsEl = $("#overview-projects-counts");
    if (!grid) return;
    const b = brief || { active_count: 0, completed_count: 0, featured_count: 0, active_items: [] };
    if (countsEl) {
      countsEl.textContent = `进行中 ${b.active_count || 0} · 过往 ${b.completed_count || 0} · ⭐ 精选 ${b.featured_count || 0}`;
    }
    const items = b.active_items || [];
    if (!items.length) {
      grid.innerHTML = `<div class="muted small">尚未收录正在执行的项目。点右上角「进入项目追踪 / 简历导出」可从 Codex / 反重力工作区一键收录，或手动补录过往项目。</div>`;
      return;
    }
    grid.innerHTML = items
      .map((p) => {
        const tags = (p.tech_stack || [])
          .slice(0, 4)
          .map((t) => `<span class="badge badge-muted mono">${esc(t)}</span>`)
          .join("");
        const msText = p.milestone_total > 0 ? `里程碑 ${p.milestone_done}/${p.milestone_total}` : "暂无里程碑";
        return `
          <article class="ov-proj-card" data-ov-proj-id="${esc(p.id)}">
            <div class="ov-proj-top">
              <span class="ov-proj-name">${p.resume_featured ? "⭐ " : ""}${esc(p.name)}</span>
              <span class="badge badge-ok">${esc(p.category || "项目")}</span>
            </div>
            <p class="ov-proj-summary">${esc(p.summary || (p.start_date ? `${p.start_date} 至今 · 点击补充项目简介` : "点击补充项目简介与简历亮点"))}</p>
            ${tags ? `<div class="proj-tags" style="margin-bottom:6px">${tags}</div>` : ""}
            <div class="ov-proj-meta">
              <span>${esc(p.role || "独立开发")}</span>
              <span class="mono">${esc(msText)}</span>
            </div>
          </article>
        `;
      })
      .join("");

    grid.querySelectorAll("[data-ov-proj-id]").forEach((card) => {
      card.addEventListener("click", async () => {
        const pid = card.dataset.ovProjId;
        if (pState.ctx && pState.ctx.activateTab) pState.ctx.activateTab("projects");
        await load(false);
        openEditorForProject(pid);
      });
    });
  }

  function setFilter(nextFilter, fromUser = false) {
    pState.filter = nextFilter;
    if (fromUser) pState.userPickedFilter = true;
    $$("#proj-filter-group .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.pfilter === nextFilter));
    renderAll();
  }

  // ---------- Main Tab Loading & Rendering ----------
  async function load(force = false) {
    try {
      const data = await api(force ? "/api/projects/discover" : "/api/projects", {
        method: force ? "POST" : "GET",
      });
      pState.data = data;
      const projCount = (data.projects || []).length;
      const candCount = (data.candidates || []).length;
      // If user has no formal projects yet and candidates were discovered, show Candidate Inbox directly
      if (projCount === 0 && candCount > 0 && (!pState.userPickedFilter || force)) {
        setFilter("candidates", false);
      } else {
        renderAll();
      }
      return data;
    } catch (e) {
      toast("加载项目列表失败: " + e.message);
      return null;
    }
  }

  function renderScanRoots() {
    const list = $("#proj-scan-roots-list");
    if (!list || !pState.data) return;
    const roots = pState.data.scan_roots || [];
    if (!roots.length) {
      list.innerHTML = '<div class="muted small">当前未配置本地扫描根目录（仅自动从 Codex / 反重力会话记录发现候选）。</div>';
      return;
    }
    list.innerHTML = roots
      .map(
        (r, idx) => `
        <div class="settings-app-item">
          <span class="mono small">${esc(maskPath(r))}</span>
          <button type="button" class="btn btn-danger btn-xs" data-del-scan-root="${idx}">移除</button>
        </div>`
      )
      .join("");
    list.querySelectorAll("[data-del-scan-root]").forEach((btn) => {
      btn.addEventListener("click", () => removeScanRoot(Number(btn.dataset.delScanRoot)));
    });
  }

  async function saveScanRoots(nextRoots, toastMsg) {
    try {
      const cfg = await api("/api/config");
      cfg.projects = cfg.projects || { scan_roots: [], active_window_days: 14, max_scan_depth: 3 };
      cfg.projects.scan_roots = nextRoots;
      await api("/api/config", { method: "PUT", body: JSON.stringify(cfg) });
      if (pState.ctx && pState.ctx.onConfigUpdated) pState.ctx.onConfigUpdated();
      await load(true);
      if (nextRoots.length > 0) setFilter("candidates", false);
      if (toastMsg) toast(toastMsg);
    } catch (e) {
      toast("更新扫描目录失败: " + e.message);
    }
  }

  async function removeScanRoot(idx) {
    const roots = [...((pState.data && pState.data.scan_roots) || [])];
    roots.splice(idx, 1);
    await saveScanRoots(roots, "已移除扫描目录并重新发现");
  }

  function matchesSearch(proj, q) {
    if (!q) return true;
    const hay = [
      proj.name,
      proj.category,
      proj.role,
      proj.summary,
      ...(proj.tech_stack || []),
      ...(proj.highlights || []),
      ...(proj.workspace_paths || []),
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(q);
  }

  function renderProjectCard(p) {
    const sm = statusMeta(p.status);
    const fmtTok = window.MonitorCharts ? window.MonitorCharts.fmtTok : (n) => String(n);
    const techHtml = (p.tech_stack || [])
      .map((t) => `<span class="badge badge-info mono">${esc(t)}</span>`)
      .join("");
    const metricHtml = (p.metrics || [])
      .map((m) => `<span class="proj-metric-chip"><strong>${esc(m.label)}</strong> ${esc(m.value)}</span>`)
      .join("");

    const hl = p.highlights || [];
    const hlHtml = hl.length
      ? `<ul class="proj-highlights">${hl
          .slice(0, 3)
          .map((x) => `<li>${esc(x)}</li>`)
          .join("")}${hl.length > 3 ? `<li class="muted">还有 ${hl.length - 3} 条亮点，点「详情 / 编辑」查看…</li>` : ""}</ul>`
      : '<div class="muted small">暂未填写简历亮点，点「详情 / 编辑」补充 STAR 成果或从里程碑一键转化。</div>';

    const linksHtml = (p.links || [])
      .map(
        (lk) =>
          `<a class="link-btn" href="${esc(lk.url)}" target="_blank" rel="noopener noreferrer">${esc(lk.label || "链接")} ↗</a>`
      )
      .join(" ");

    const staleHtml = p.stale_active_hint
      ? `<div class="proj-stale-hint">
           <span>已连续 ${esc(p.inactive_days)} 天无 Git / AI 活动</span>
           <button type="button" class="btn btn-outline btn-xs" data-proj-mark-done="${esc(p.id)}">标为过往项目</button>
         </div>`
      : "";

    const git = p.git || {};
    const ai = p.ai_stats || {};
    const ms = p.milestone_progress || { done: 0, total: 0 };
    const gitPart = git.is_git
      ? `Git: ${git.commit_count} 提交${git.branch ? ` (${git.branch})` : ""}`
      : "无本地 Git";
    const aiPart =
      ai.discovered_session_count > 0 || ai.total_tokens > 0
        ? `AI: ${ai.discovered_session_count || ai.session_count} 会话 · ${fmtTok(ai.total_tokens || 0)} tok`
        : "无关联 AI 会话";
    const msPart = `里程碑: ${ms.done}/${ms.total}`;
    const lastPart = p.last_activity_ts ? `最近活跃: ${fmtDateShort(p.last_activity_ts)}` : "";
    const pathPart = (p.workspace_paths || []).length ? `目录: ${maskPath(p.workspace_paths[0])}` : "";

    const quickStatusBtn =
      p.status === "active"
        ? `<button type="button" class="btn btn-outline btn-xs" data-proj-mark-done="${esc(p.id)}">标为已完成</button>`
        : `<button type="button" class="btn btn-outline btn-xs" data-proj-mark-active="${esc(p.id)}">恢复进行中</button>`;

    return `
      <article class="proj-card status-${esc(p.status)}">
        <div class="proj-card-head">
          <div class="proj-card-title-wrap">
            <div class="proj-card-title">
              <span class="badge ${sm.cls}">${sm.label}</span>
              <span class="badge badge-muted">${esc(p.category || "个人项目")}</span>
              <span>${esc(p.name)}</span>
            </div>
            <div class="proj-card-meta">${esc(p.role || "独立开发")} · <span class="mono">${esc(fmtPeriod(p))}</span> ${linksHtml}</div>
          </div>
          <button type="button" class="proj-star-btn ${p.resume_featured ? "featured" : ""}" data-proj-star="${esc(p.id)}" title="切换是否为简历精选项目">
            ${p.resume_featured ? "⭐ 简历精选" : "☆ 设为精选"}
          </button>
        </div>

        ${p.summary ? `<p class="proj-summary">${esc(p.summary)}</p>` : ""}
        ${techHtml || metricHtml ? `<div class="proj-tags">${techHtml}${metricHtml}</div>` : ""}
        ${hlHtml}
        ${staleHtml}

        <div class="proj-evidence-strip mono">
          <span>${esc(gitPart)}</span>
          <span>${esc(aiPart)}</span>
          <span>${esc(msPart)}</span>
          ${lastPart ? `<span>${esc(lastPart)}</span>` : ""}
          ${pathPart ? `<span>${esc(pathPart)}</span>` : ""}
        </div>

        <div class="proj-card-actions">
          <div class="panel-actions">
            <button type="button" class="btn btn-primary btn-xs" data-proj-copy="${esc(p.id)}">复制简历段落</button>
            <button type="button" class="btn btn-outline btn-xs" data-proj-edit="${esc(p.id)}">详情 / 编辑</button>
          </div>
          ${quickStatusBtn}
        </div>
      </article>
    `;
  }

  function renderCandidateCard(c, idx) {
    const srcHtml = (c.sources || [])
      .map((s) => `<span class="badge badge-info">${esc(sourceLabel(s))}</span>`)
      .join("");
    const stackHtml = (c.tech_stack || [])
      .map((t) => `<span class="badge badge-muted mono">${esc(t)}</span>`)
      .join("");
    const g = c.git || {};
    const statusText = c.suggested_status === "active" ? "初判：正在执行" : "初判：过往项目";
    const titlesHtml = (c.recent_titles || []).length
      ? `<div class="muted small">最近会话：${esc(
          isPrivacy() ? `[隐私模式已隐藏 ${c.recent_titles.length} 条会话标题]` : c.recent_titles.slice(0, 2).join(" / ")
        )}</div>`
      : "";

    return `
      <article class="proj-card is-candidate">
        <div class="proj-card-head">
          <div class="proj-card-title-wrap">
            <div class="proj-card-title">
              <span>${esc(c.suggested_name)}</span>
              ${srcHtml}
              <span class="badge ${c.suggested_status === "active" ? "badge-ok" : "badge-muted"}">${statusText}</span>
            </div>
            <div class="proj-card-meta mono">${esc(maskPath(c.path))}</div>
          </div>
        </div>
        ${stackHtml ? `<div class="proj-tags">${stackHtml}</div>` : ""}
        ${titlesHtml}
        <div class="proj-evidence-strip mono">
          <span>${g.is_git ? `Git 仓库${g.branch ? ` (${g.branch})` : ""}` : "普通项目目录"}</span>
          <span>AI 会话: ${c.ai_session_count || 0}</span>
          <span>周期: ${esc(c.suggested_start_date || "--")}${c.suggested_end_date ? " ~ " + esc(c.suggested_end_date) : ""}</span>
          <span>最近活跃: ${fmtDateShort(c.last_activity_ts)}</span>
        </div>
        <div class="proj-card-actions">
          <div class="panel-actions">
            <button type="button" class="btn btn-primary btn-xs" data-cand-adopt="${idx}">一键收录</button>
            <button type="button" class="btn btn-outline btn-xs" data-cand-edit="${idx}">编辑后收录</button>
          </div>
          <button type="button" class="btn btn-danger btn-xs" data-cand-ignore="${idx}">忽略</button>
        </div>
      </article>
    `;
  }

  function renderAll() {
    if (!pState.data) return;
    const { projects = [], candidates = [], ignored_paths = [], counts = {} } = pState.data;
    $("#proj-cnt-active").textContent = String(counts.active || 0);
    $("#proj-cnt-completed").textContent = String((counts.completed || 0) + (counts.paused || 0));
    $("#proj-cnt-featured").textContent = String(counts.featured || 0);
    $("#proj-cnt-candidates").textContent = String(counts.candidates || 0);
    $("#proj-tab-cand-num").textContent = String(counts.candidates || 0);

    renderScanRoots();

    const q = (pState.search || "").trim().toLowerCase();
    const isCandTab = pState.filter === "candidates";
    $("#proj-formal-view").classList.toggle("hidden", isCandTab);
    $("#proj-candidates-view").classList.toggle("hidden", !isCandTab);

    if (isCandTab) {
      const filtCands = candidates.filter((c) => {
        if (!q) return true;
        return [c.suggested_name, c.path, ...(c.tech_stack || []), ...(c.recent_titles || [])]
          .join(" ")
          .toLowerCase()
          .includes(q);
      });
      const cGrid = $("#proj-candidates-grid");
      cGrid.innerHTML = filtCands.length
        ? filtCands.map((c) => renderCandidateCard(c, candidates.indexOf(c))).join("")
        : '<div class="panel empty-cell">暂无待收录的候选项目（可点「配置扫描目录」添加本地代码文件夹，或点「+ 新建项目」手动补录过往项目）。</div>';

      cGrid.querySelectorAll("[data-cand-adopt]").forEach((btn) => {
        btn.addEventListener("click", () => adoptCandidate(candidates[Number(btn.dataset.candAdopt)], false));
      });
      cGrid.querySelectorAll("[data-cand-edit]").forEach((btn) => {
        btn.addEventListener("click", () => adoptCandidate(candidates[Number(btn.dataset.candEdit)], true));
      });
      cGrid.querySelectorAll("[data-cand-ignore]").forEach((btn) => {
        btn.addEventListener("click", () => ignoreCandidate(candidates[Number(btn.dataset.candIgnore)]));
      });

      const igDet = $("#proj-ignored-details");
      $("#proj-ignored-count").textContent = String(ignored_paths.length);
      igDet.classList.toggle("hidden", ignored_paths.length === 0);
      $("#proj-ignored-list").innerHTML = ignored_paths
        .map(
          (ig) => `
          <div class="settings-app-item">
            <span class="mono small">${esc(maskPath(ig.raw_path))}</span>
            <button type="button" class="btn btn-outline btn-xs" data-unignore="${esc(ig.norm_path)}">恢复候选</button>
          </div>`
        )
        .join("");
      $("#proj-ignored-list")
        .querySelectorAll("[data-unignore]")
        .forEach((btn) => {
          btn.addEventListener("click", async () => {
            await api(`/api/projects/ignore?norm_path=${encodeURIComponent(btn.dataset.unignore)}`, { method: "DELETE" });
            toast("已恢复到候选收件箱");
            await load(false);
          });
        });
      return;
    }

    // Formal projects list
    let filtered = projects.filter((p) => matchesSearch(p, q));
    if (pState.filter === "featured") filtered = filtered.filter((p) => p.resume_featured);

    const activeList = filtered.filter((p) => p.status === "active");
    const pastList = filtered.filter((p) => p.status !== "active");

    const showActiveSec = pState.filter !== "completed";
    const showPastSec = pState.filter !== "active";

    $("#proj-active-section").classList.toggle("hidden", !showActiveSec);
    $("#proj-past-section").classList.toggle("hidden", !showPastSec);

    $("#proj-active-sub").textContent = `${activeList.length} 个项目`;
    $("#proj-past-sub").textContent = `${pastList.length} 个项目`;

    const aGrid = $("#proj-active-grid");
    aGrid.innerHTML = activeList.length
      ? activeList.map(renderProjectCard).join("")
      : `<div class="panel empty-cell">${
          candidates.length
            ? `<div>暂无已收录的进行中项目；系统已自动发现 <strong>${candidates.length}</strong> 个本机候选项目。</div><div style="margin-top:8px"><button type="button" class="btn btn-primary btn-sm" data-goto-candidates>前往候选收件箱一键收录 (${candidates.length}) →</button></div>`
            : "暂无进行中项目，点击上方「+ 新建项目」或「配置扫描目录」添加。"
        }</div>`;

    aGrid.querySelectorAll("[data-goto-candidates]").forEach((btn) => {
      btn.addEventListener("click", () => setFilter("candidates", true));
    });

    const pGrid = $("#proj-past-grid");
    pGrid.innerHTML = pastList.length
      ? pastList.map(renderProjectCard).join("")
      : '<div class="panel empty-cell">暂无过往项目记录，可点「+ 新建项目」补录历史项目或从「候选收件箱」收录。</div>';

    bindProjectCardEvents($("#proj-formal-view"));
  }

  function bindProjectCardEvents(container) {
    container.querySelectorAll("[data-proj-star]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const p = findProject(btn.dataset.projStar);
        if (!p) return;
        await api(`/api/projects/${encodeURIComponent(p.id)}`, {
          method: "PUT",
          body: JSON.stringify({ resume_featured: !p.resume_featured }),
        });
        toast(!p.resume_featured ? `已将「${p.name}」标为 ⭐ 简历精选` : `已取消「${p.name}」的精选标记`);
        await load(false);
      });
    });

    container.querySelectorAll("[data-proj-copy]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = findProject(btn.dataset.projCopy);
        if (p) copyResumeText(p.resume_markdown || "", p.name);
      });
    });

    container.querySelectorAll("[data-proj-edit]").forEach((btn) => {
      btn.addEventListener("click", () => openEditorForProject(btn.dataset.projEdit));
    });

    container.querySelectorAll("[data-proj-mark-done]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const p = findProject(btn.dataset.projMarkDone);
        if (!p) return;
        const ym = new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" }).slice(0, 7);
        await api(`/api/projects/${encodeURIComponent(p.id)}`, {
          method: "PUT",
          body: JSON.stringify({ status: "completed", status_locked: true, end_date: p.end_date || ym }),
        });
        toast(`已将「${p.name}」归入过往项目（状态已锁定）`);
        await load(false);
      });
    });

    container.querySelectorAll("[data-proj-mark-active]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const p = findProject(btn.dataset.projMarkActive);
        if (!p) return;
        await api(`/api/projects/${encodeURIComponent(p.id)}`, {
          method: "PUT",
          body: JSON.stringify({ status: "active", status_locked: true, end_date: "" }),
        });
        toast(`已将「${p.name}」恢复为正在执行`);
        await load(false);
      });
    });
  }

  function findProject(id) {
    return ((pState.data && pState.data.projects) || []).find((x) => x.id === id) || null;
  }

  async function adoptCandidate(cand, openEditorFirst) {
    if (!cand) return;
    const prefill = {
      name: cand.suggested_name,
      status: cand.suggested_status || "active",
      status_locked: false,
      resume_featured: false,
      category: "个人项目",
      role: "独立开发",
      summary: "",
      start_date: cand.suggested_start_date || "",
      end_date: cand.suggested_end_date || "",
      workspace_paths: [cand.path],
      tech_stack: cand.tech_stack || [],
      highlights: [],
      metrics: [],
      links: cand.git && cand.git.remote_url ? [{ label: "GitHub", url: cand.git.remote_url }] : [],
      notes: "",
    };
    if (openEditorFirst) {
      openEditorModal(prefill, { isNew: true, detectedStack: cand.tech_stack || [], detectedRemote: (cand.git && cand.git.remote_url) || "" });
      return;
    }
    try {
      await api("/api/projects", { method: "POST", body: JSON.stringify(prefill) });
      toast(`已收录「${prefill.name}」到正式项目`);
      await load(false);
    } catch (e) {
      toast("收录失败: " + e.message);
    }
  }

  async function ignoreCandidate(cand) {
    if (!cand) return;
    try {
      await api("/api/projects/ignore", { method: "POST", body: JSON.stringify({ path: cand.path }) });
      toast(`已忽略候选目录「${cand.suggested_name}」`);
      await load(false);
    } catch (e) {
      toast("忽略失败: " + e.message);
    }
  }

  // ---------- Project Detail & Resume Editor Modal ----------
  function openEditorForProject(projectId) {
    const p = findProject(projectId);
    if (!p) return;
    openEditorModal(p, {
      isNew: false,
      detectedStack: p.detected_tech_stack || [],
      detectedRemote: (p.git && p.git.remote_url) || "",
    });
  }

  function openEditorModal(proj, opts = {}) {
    const isNew = !!opts.isNew;
    pState.editingId = isNew ? null : proj.id;
    pState.editingDetectedStack = opts.detectedStack || [];
    pState.editingDetectedRemote = opts.detectedRemote || "";

    $("#proj-modal-title").textContent = isNew ? "新建项目与简历档案" : `编辑项目：${proj.name}`;
    $("#pe-id").value = isNew ? "" : proj.id;
    $("#pe-name").value = proj.name || "";
    $("#pe-status").value = proj.status || "active";
    $("#pe-category").value = proj.category || "个人项目";
    $("#pe-role").value = proj.role || "独立开发";
    $("#pe-start").value = proj.start_date || "";
    $("#pe-end").value = proj.end_date || "";
    $("#pe-featured").checked = !!proj.resume_featured;
    $("#pe-summary").value = proj.summary || "";
    $("#pe-tech").value = (proj.tech_stack || []).join(", ");
    $("#pe-highlights").value = (proj.highlights || []).join("\n");
    $("#pe-metrics").value = (proj.metrics || []).map((m) => `${m.label}: ${m.value}`).join("\n");
    $("#pe-links").value = (proj.links || []).map((lk) => `${lk.label} | ${lk.url}`).join("\n");
    $("#pe-paths").value = (proj.workspace_paths || []).join("\n");
    $("#pe-notes").value = proj.notes || "";

    $("#btn-pe-fill-stack").classList.toggle("hidden", !pState.editingDetectedStack.length);
    $("#btn-pe-fill-remote").classList.toggle("hidden", !pState.editingDetectedRemote);
    $("#btn-pe-delete").classList.toggle("hidden", isNew);
    $("#btn-pe-copy").classList.toggle("hidden", isNew);

    $("#pe-ms-add-row").classList.toggle("hidden", isNew);
    $("#pe-ms-unsaved-hint").classList.toggle("hidden", !isNew);
    $("#pe-evidence-card").classList.toggle("hidden", isNew);

    if (!isNew) {
      renderModalMilestones(proj);
      renderModalEvidence(proj);
    } else {
      $("#pe-milestones-list").innerHTML = "";
      $("#pe-ms-progress").textContent = "0 / 0";
    }

    $("#project-editor-modal").classList.remove("hidden");
  }

  function closeEditorModal() {
    $("#project-editor-modal").classList.add("hidden");
    pState.editingId = null;
  }

  function renderModalMilestones(proj) {
    const list = $("#pe-milestones-list");
    const ms = proj.milestones || [];
    const done = ms.filter((m) => m.done).length;
    $("#pe-ms-progress").textContent = `${done} / ${ms.length}`;

    if (!ms.length) {
      list.innerHTML = '<div class="muted small">暂无阶段里程碑，可在下方添加。</div>';
      return;
    }

    list.innerHTML = ms
      .map(
        (m) => `
        <div class="ms-row ${m.done ? "done" : ""}">
          <label class="ms-row-left">
            <input type="checkbox" data-ms-toggle="${esc(m.id)}" ${m.done ? "checked" : ""} />
            <span>${esc(m.title)}</span>
          </label>
          <div class="ms-row-actions">
            ${
              m.promoted_to_highlight
                ? '<span class="badge badge-ok">已转亮点</span>'
                : `<button type="button" class="btn btn-outline btn-xs" data-ms-promote="${esc(m.id)}" title="完成并写入左侧简历 STAR 亮点">✨ 转亮点</button>`
            }
            <button type="button" class="btn btn-danger btn-xs" data-ms-del="${esc(m.id)}">删</button>
          </div>
        </div>`
      )
      .join("");

    list.querySelectorAll("[data-ms-toggle]").forEach((cb) => {
      cb.addEventListener("change", async () => {
        await api(`/api/projects/${encodeURIComponent(proj.id)}/milestones/${encodeURIComponent(cb.dataset.msToggle)}`, {
          method: "PATCH",
          body: JSON.stringify({ done: cb.checked }),
        });
        await reloadAndRefreshModal(proj.id);
      });
    });

    list.querySelectorAll("[data-ms-promote]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(
          `/api/projects/${encodeURIComponent(proj.id)}/milestones/${encodeURIComponent(btn.dataset.msPromote)}/promote`,
          { method: "POST", body: JSON.stringify({}) }
        );
        toast("已将该里程碑写入简历亮点列表");
        await reloadAndRefreshModal(proj.id, { syncHighlightsTextarea: true });
      });
    });

    list.querySelectorAll("[data-ms-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/projects/${encodeURIComponent(proj.id)}/milestones/${encodeURIComponent(btn.dataset.msDel)}`, {
          method: "DELETE",
        });
        await reloadAndRefreshModal(proj.id);
      });
    });
  }

  function renderModalEvidence(proj) {
    const g = proj.git || {};
    const ai = proj.ai_stats || {};
    const fmtTok = window.MonitorCharts ? window.MonitorCharts.fmtTok : (n) => String(n);

    const commitsHtml = (g.recent_commits || []).length
      ? `<ul class="proj-ev-list">${g.recent_commits
          .map((c) => `<li><span class="mono">${esc(c.hash)}</span> · ${fmtDateShort(c.ts)} · ${esc(c.subject)}</li>`)
          .join("")}</ul>`
      : '<div class="muted small" style="margin-top:4px">未检测到本地 Git 仓库或暂无提交记录。</div>';

    $("#pe-git-box").innerHTML = `
      <div><strong>Git 提交记录</strong> ${g.is_git ? `<span class="badge badge-ok mono">${g.commit_count} commits · ${esc(g.branch)}</span>` : '<span class="badge badge-muted">未关联</span>'}</div>
      ${commitsHtml}
    `;

    const sessions = ai.sessions || [];
    const sessHtml = sessions.length
      ? `<ul class="proj-ev-list">${sessions
          .slice(0, 8)
          .map(
            (s, i) =>
              `<li>${esc(isPrivacy() ? `[隐私模式已隐藏会话 #${i + 1}]` : (s.session_title || s.session_id).slice(0, 56))} · <span class="mono">${fmtTok(s.total_tokens)} tok</span></li>`
          )
          .join("")}</ul>`
      : '<div class="muted small" style="margin-top:4px">未匹配到已入库的 AI Token 会话（请确认已绑定本机工作区路径）。</div>';

    $("#pe-ai-box").innerHTML = `
      <div><strong>关联 AI 开发投入</strong> <span class="badge badge-info mono">${ai.discovered_session_count || 0} 会话 · ${fmtTok(ai.total_tokens || 0)} tok · $${Number(ai.cost_usd || 0).toFixed(2)} / ¥${Number(ai.cost_cny || 0).toFixed(1)}</span></div>
      ${sessHtml}
    `;
  }

  async function reloadAndRefreshModal(projectId, opts = {}) {
    await load(false);
    const updated = findProject(projectId);
    if (!updated) return;
    renderModalMilestones(updated);
    renderModalEvidence(updated);
    if (opts.syncHighlightsTextarea) {
      $("#pe-highlights").value = (updated.highlights || []).join("\n");
    }
  }

  function parseEditorPayload() {
    const tech = $("#pe-tech")
      .value.split(/[,，\n]/)
      .map((s) => s.trim())
      .filter(Boolean);
    const highlights = $("#pe-highlights")
      .value.split("\n")
      .map((s) => s.replace(/^[-•*]\s*/, "").trim())
      .filter(Boolean);
    const metrics = $("#pe-metrics")
      .value.split("\n")
      .map((line) => line.trim())
      .filter(Boolean)
      .map((line) => {
        const idx = line.search(/[:：]/);
        if (idx >= 0) {
          return { label: line.slice(0, idx).trim(), value: line.slice(idx + 1).trim() };
        }
        return { label: line, value: "" };
      });
    const links = $("#pe-links")
      .value.split("\n")
      .map((line) => line.trim())
      .filter(Boolean)
      .map((line) => {
        if (line.includes("|")) {
          const [lbl, url] = line.split("|", 2);
          return { label: lbl.trim() || "链接", url: url.trim() };
        }
        return { label: line.includes("github.com") ? "GitHub" : "链接", url: line };
      })
      .filter((x) => x.url);
    const paths = $("#pe-paths")
      .value.split("\n")
      .map((s) => s.trim())
      .filter(Boolean);

    return {
      name: $("#pe-name").value.trim(),
      status: $("#pe-status").value,
      status_locked: true,
      category: $("#pe-category").value,
      role: $("#pe-role").value.trim() || "独立开发",
      start_date: $("#pe-start").value.trim(),
      end_date: $("#pe-end").value.trim(),
      resume_featured: $("#pe-featured").checked,
      summary: $("#pe-summary").value.trim(),
      tech_stack: tech,
      highlights,
      metrics,
      links,
      workspace_paths: paths,
      notes: $("#pe-notes").value,
    };
  }

  // ---------- Event Bindings ----------
  function init(ctx) {
    pState.ctx = ctx;

    $$("#proj-filter-group .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => setFilter(btn.dataset.pfilter, true));
    });

    $("#proj-search").addEventListener("input", (e) => {
      pState.search = e.target.value;
      renderAll();
    });

    const candBadge = $("#proj-badge-candidates");
    if (candBadge) {
      candBadge.addEventListener("click", () => setFilter("candidates", true));
      candBadge.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          setFilter("candidates", true);
        }
      });
    }

    $("#btn-proj-new").addEventListener("click", () => {
      const ym = new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" }).slice(0, 7);
      openEditorModal(
        {
          name: "",
          status: "completed",
          category: "个人项目",
          role: "独立开发",
          start_date: ym,
          end_date: "",
          resume_featured: true,
          summary: "",
          tech_stack: [],
          highlights: [],
          metrics: [],
          links: [],
          workspace_paths: [],
          notes: "",
        },
        { isNew: true }
      );
    });

    $("#btn-proj-discover").addEventListener("click", async () => {
      const btn = $("#btn-proj-discover");
      btn.disabled = true;
      btn.textContent = "发现中...";
      try {
        const data = await load(true);
        if (data) {
          const cands = (data.candidates || []).length;
          const projs = (data.projects || []).length;
          if (cands > 0 && pState.filter !== "candidates" && projs === 0) {
            setFilter("candidates", false);
          }
          toast(
            cands > 0
              ? `已发现 ${cands} 个待收录候选项目（当前已收录 ${projs} 个），可在「候选收件箱」一键收录`
              : `刷新完成（当前已收录 ${projs} 个项目，暂无新候选；可点「配置扫描目录」添加本地文件夹）`
          );
        }
      } finally {
        btn.disabled = false;
        btn.textContent = "刷新发现";
      }
    });

    $("#btn-proj-toggle-roots").addEventListener("click", () => {
      $("#proj-roots-panel").classList.toggle("hidden");
    });
    $("#btn-proj-close-roots").addEventListener("click", () => {
      $("#proj-roots-panel").classList.add("hidden");
    });

    $("#proj-add-root-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const raw = $("#proj-new-root").value.trim();
      if (!raw) return;
      const roots = [...((pState.data && pState.data.scan_roots) || [])];
      if (!roots.includes(raw)) roots.push(raw);
      $("#proj-new-root").value = "";
      await saveScanRoots(roots, `已添加扫描目录 ${raw} 并完成发现`);
    });

    $("#btn-proj-export-md").addEventListener("click", () => {
      const scope = $("#proj-export-scope").value || "featured";
      const a = document.createElement("a");
      a.href = `/api/projects/export/markdown?scope=${encodeURIComponent(scope)}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast("正在下载简历 Markdown 素材（已剥离本机路径与内部备忘）");
    });

    $("#btn-proj-export-json").addEventListener("click", () => {
      const a = document.createElement("a");
      a.href = "/api/projects/export/json";
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast("正在下载项目追踪 JSON 完整备份");
    });

    $("#btn-proj-import-json").addEventListener("click", () => {
      $("#proj-import-file").value = "";
      $("#proj-import-file").click();
    });

    $("#proj-import-file").addEventListener("change", async (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      try {
        const text = await file.text();
        const parsed = JSON.parse(text);
        const res = await api("/api/projects/import/json", { method: "POST", body: JSON.stringify(parsed) });
        const imp = res.imported || {};
        toast(`已导入 ${imp.projects || 0} 个项目与 ${imp.milestones || 0} 条里程碑`);
        await load(false);
      } catch (err) {
        toast("导入 JSON 失败: " + err.message);
      }
    });

    $("#btn-proj-modal-close").addEventListener("click", closeEditorModal);
    $("#project-editor-modal").addEventListener("click", (e) => {
      if (e.target === $("#project-editor-modal")) closeEditorModal();
    });

    $("#btn-pe-fill-stack").addEventListener("click", () => {
      const cur = $("#pe-tech")
        .value.split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
      for (const t of pState.editingDetectedStack) {
        if (!cur.includes(t)) cur.push(t);
      }
      $("#pe-tech").value = cur.join(", ");
    });

    $("#btn-pe-fill-remote").addEventListener("click", () => {
      const cur = $("#pe-links").value.trim();
      const line = `GitHub | ${pState.editingDetectedRemote}`;
      if (!cur.includes(pState.editingDetectedRemote)) {
        $("#pe-links").value = cur ? `${cur}\n${line}` : line;
      }
    });

    let projSaveInFlight = false;
    $("#proj-editor-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (projSaveInFlight) return;
      const payload = parseEditorPayload();
      if (!payload.name) {
        toast("请填写项目名称");
        return;
      }
      const submitBtn = $("#proj-editor-form button[type='submit']");
      projSaveInFlight = true;
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "保存中...";
      }
      try {
        if (pState.editingId) {
          await api(`/api/projects/${encodeURIComponent(pState.editingId)}`, {
            method: "PUT",
            body: JSON.stringify(payload),
          });
          toast(`已保存「${payload.name}」`);
          await load(false);
          closeEditorModal();
        } else {
          const res = await api("/api/projects", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          toast(`已创建项目「${payload.name}」`);
          await load(false);
          if (res.project && res.project.id) {
            openEditorForProject(res.project.id);
          } else {
            closeEditorModal();
          }
        }
      } catch (err) {
        toast("保存项目失败: " + err.message);
      } finally {
        projSaveInFlight = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = "保存项目";
        }
      }
    });

    $("#btn-pe-copy").addEventListener("click", () => {
      const p = pState.editingId ? findProject(pState.editingId) : null;
      if (p) copyResumeText(p.resume_markdown || "", p.name);
    });

    $("#btn-pe-delete").addEventListener("click", async () => {
      const p = pState.editingId ? findProject(pState.editingId) : null;
      if (!p) return;
      if (!confirm(`确定删除项目「${p.name}」的追踪记录吗？（不会删除你电脑上的代码文件）`)) return;
      try {
        await api(`/api/projects/${encodeURIComponent(p.id)}`, { method: "DELETE" });
        toast(`已删除项目记录「${p.name}」`);
        closeEditorModal();
        await load(false);
      } catch (err) {
        toast("删除失败: " + err.message);
      }
    });

    $("#btn-pe-ms-add").addEventListener("click", async () => {
      const pid = pState.editingId;
      const inp = $("#pe-ms-input");
      const title = inp.value.trim();
      if (!pid || !title) return;
      try {
        await api(`/api/projects/${encodeURIComponent(pid)}/milestones`, {
          method: "POST",
          body: JSON.stringify({ title, done: false }),
        });
        inp.value = "";
        await reloadAndRefreshModal(pid);
      } catch (err) {
        toast("添加里程碑失败: " + err.message);
      }
    });

    $("#pe-ms-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        $("#btn-pe-ms-add").click();
      }
    });
  }

  return {
    init,
    load,
    renderOverviewBrief,
    refreshView: () => {
      if (pState.data) renderAll();
      if (pState.editingId) {
        const p = findProject(pState.editingId);
        if (p) renderModalEvidence(p);
      }
    },
  };
})();

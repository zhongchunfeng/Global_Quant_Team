/* Quant Team V4.0 — 全球风险控制面 (FRM) · 历史记录 · 全栈十席统一风险数据模型前端模块 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const rState = {
    activeTab: "TAIL", // TAIL | CONTAGION | CREDIT | SANDBOX | HISTORY | SEATS | SECURITY
    terminal: null,    // GET /api/risk-model/terminal
    seatsData: null,   // GET /api/risk-model/seats
    selectedSeat: "risk",
    replaySnapshotId: null,
    bucketFilter: "ALL",
    vertexSort: "default",
    customPortfolio: null,
    history: {
      days: 180,
      regime: "ALL",
      startDate: "",
      endDate: "",
      limit: 50,
      offset: 0,
      total: 0,
      subTab: "pit", // pit | snaplog | modelsnaps
      rows: [],
      snapshots: [],
      modelSnapshots: [],
      chartSeries: [],
    },
    initialized: false,
  };

  function host() {
    return window.QuantConsoleHost || {};
  }

  function esc(s) {
    return host().escapeHtml ? host().escapeHtml(s) : String(s ?? "");
  }

  function fmtNum(v, digits = 2, suffix = "") {
    if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return "--";
    return `${Number(v).toFixed(digits)}${suffix}`;
  }

  function fmtSigned(v, digits = 1, suffix = "") {
    if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return "--";
    const n = Number(v);
    return `${n >= 0 ? "+" : ""}${n.toFixed(digits)}${suffix}`;
  }

  function regimeBadgeClass(regime) {
    const r = String(regime || "").toUpperCase();
    if (r === "NORMAL") return "green";
    if (r === "FRAGILE") return "amber";
    if (r === "STRESS" || r === "CRISIS") return "red";
    return "";
  }

  /* ---- Tooltip 悬浮框（零外部依赖） ---- */
  function showTooltip(ev, html) {
    const tip = $("risk-svg-tooltip");
    if (!tip) return;
    tip.innerHTML = html;
    tip.classList.remove("hidden");
    const pad = 14;
    let x = ev.clientX + pad;
    let y = ev.clientY + pad;
    const rect = tip.getBoundingClientRect();
    if (x + rect.width > window.innerWidth - 12) x = Math.max(10, ev.clientX - rect.width - pad);
    if (y + rect.height > window.innerHeight - 12) y = Math.max(10, ev.clientY - rect.height - pad);
    tip.style.left = `${x}px`;
    tip.style.top = `${y}px`;
  }

  function hideTooltip() {
    const tip = $("risk-svg-tooltip");
    if (tip) tip.classList.add("hidden");
  }

  /* ---- 原生 <dialog> 辅助（Modern Web Guidance 规范 + Safari closedby 降级） ---- */
  function setupNativeDialogLightDismiss(dialog) {
    if (!dialog || dialog.dataset.ldBound) return;
    dialog.dataset.ldBound = "1";
    dialog.addEventListener("close", () => {
      dialog.returnValue = "";
    });
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      const outside = (e) => {
        const r = dialog.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (e) => { pressedOutside = outside(e); });
      dialog.addEventListener("pointerup", (e) => {
        if (pressedOutside && outside(e)) dialog.close();
      });
    }
  }

  function openDetailDialog(title, bodyHtml) {
    const dlg = $("risk-detail-dialog");
    if (!dlg) return;
    setupNativeDialogLightDismiss(dlg);
    $("risk-detail-title").textContent = title;
    $("risk-detail-body").innerHTML = bodyHtml;
    if (!dlg.open) dlg.showModal();
  }

  async function openSr26ModelsDialog() {
    const dlg = $("sr26-models-dialog");
    if (!dlg) return;
    setupNativeDialogLightDismiss(dlg);
    const listEl = $("sr26-models-list");
    const detailEl = $("sr26-model-detail");
    listEl.innerHTML = `<div class="card-sub">正在按需加载 SR 26-2 14 项模型治理台账...</div>`;
    detailEl.innerHTML = "";
    if (!dlg.open) dlg.showModal();

    let models = rState.sr26ModelsCache || [];
    if (!models.length) {
      try {
        const qs = rState.replaySnapshotId ? `?snapshot_id=${encodeURIComponent(rState.replaySnapshotId)}` : "";
        const res = await host().apiFetch(`/api/risk-model/models${qs}`);
        models = res.models || [];
        if (!rState.replaySnapshotId) rState.sr26ModelsCache = models;
      } catch (err) {
        listEl.innerHTML = `<div class="badge red">加载台账失败: ${esc(err.message)}</div>`;
        return;
      }
    }
    if (!models.length) {
      listEl.innerHTML = `<div class="card-sub">尚未拉取到 SR 26-2 模型台账（请确认 :8703 在线或已执行同步）。</div>`;
      detailEl.innerHTML = "";
      return;
    }
    const renderModel = (idx) => {
      const m = models[idx] || models[0];
      listEl.querySelectorAll(".sr26-item-btn").forEach((b, i) => b.classList.toggle("active", i === idx));
      const mdHtml = host().renderSafeMarkdown ? host().renderSafeMarkdown(m.markdown_body || "") : `<pre>${esc(m.markdown_body || "")}</pre>`;
      detailEl.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
          <strong>${esc(m.model_id)} · ${esc(m.title)}</strong>
          <span class="badge green mono">${esc(m.tier || "")} · ${esc(m.status || "")}</span>
        </div>
        <div class="card-sub" style="margin-bottom:10px;"><strong>假设与边界：</strong>${esc(m.assumptions_and_limits || "--")}</div>
        <div class="md-view" style="max-height:48vh;overflow:auto;border:1px solid var(--border);border-radius:6px;padding:12px;background:var(--surface-low);">${mdHtml}</div>
      `;
    };
    listEl.innerHTML = models.map((m, i) => `
      <button type="button" class="sr26-item-btn ${i === 0 ? "active" : ""}" data-midx="${i}">
        <div class="mono" style="font-size:11px;color:var(--primary);">${esc(m.model_id)}</div>
        <div>${esc(m.title)}</div>
      </button>
    `).join("");
    listEl.querySelectorAll(".sr26-item-btn").forEach((btn) => {
      btn.addEventListener("click", () => renderModel(Number(btn.dataset.midx || 0)));
    });
    renderModel(0);
  }

  /* ---- 切换子面板 Tab ---- */
  function switchRiskTab(tabKey) {
    rState.activeTab = tabKey;
    document.querySelectorAll("#frm-tablist .frm-tab").forEach((btn) => {
      const active = btn.dataset.rtab === tabKey;
      btn.setAttribute("aria-selected", active ? "true" : "false");
      if (active && typeof btn.scrollIntoView === "function") {
        btn.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
    });
    ["TAIL", "CONTAGION", "CREDIT", "SANDBOX", "HISTORY", "SEATS", "SECURITY"].forEach((k) => {
      const panel = $(`frm-panel-${k}`);
      if (panel) panel.hidden = k !== tabKey;
    });
    renderActiveTab();
  }

  /* ---- 主数据加载 ---- */
  async function loadTerminal(force = false) {
    const qs = new URLSearchParams();
    if (force) qs.set("force", "1");
    if (rState.replaySnapshotId) qs.set("snapshot_id", String(rState.replaySnapshotId));
    try {
      const data = await host().apiFetch(`/api/risk-model/terminal${qs.toString() ? `?${qs}` : ""}`);
      rState.terminal = data;
      rState.customPortfolio = null;
      renderHeroAndBuckets();
      renderOverviewBanner();
      renderActiveTab();
    } catch (err) {
      console.error("loadTerminal failed:", err);
      const warnEl = $("frm-warnings-bar");
      if (warnEl) {
        warnEl.textContent = `加载全球风险控制面失败: ${err.message}`;
        warnEl.classList.remove("hidden");
      }
    }
  }

  async function loadSeatsData() {
    const qs = rState.replaySnapshotId ? `?snapshot_id=${encodeURIComponent(rState.replaySnapshotId)}` : "";
    try {
      rState.seatsData = await host().apiFetch(`/api/risk-model/seats${qs}`);
      if (rState.activeTab === "SEATS") renderSeatsTab();
    } catch (err) {
      console.error("loadSeatsData failed:", err);
    }
  }

  function renderOverviewBanner() {
    const t = rState.terminal;
    if (!t || !t.model) return;
    const sc = t.model.shared_core || {};
    const km = t.model.kpi_map || {};
    const reg = sc.regime || "UNINITIALIZED";
    const rc = regimeBadgeClass(reg);
    const dotCls = rc === "green" ? "green" : (rc === "amber" ? "amber" : "red");

    const pill = $("pill-l0");
    if (pill) {
      pill.className = `telemetry-pill telemetry-pill-btn mono ${rc === "green" ? "ok" : (rc === "amber" ? "warn" : "err")}`;
      pill.innerHTML = `<span class="dot ${dotCls}"></span>L0: ${esc(reg)} ${fmtNum(sc.composite_stress_score, 1)}`;
    }
    const navBadge = $("nav-l0-badge");
    if (navBadge) {
      navBadge.textContent = reg === "UNINITIALIZED" ? "FRM" : reg;
      navBadge.className = `nav-badge ${rc === "amber" || rc === "red" ? "amber" : ""}`;
    }

    const ovReg = $("ov-l0-regime");
    if (ovReg) {
      ovReg.textContent = `REGIME: ${reg} (${fmtNum(sc.composite_stress_score, 1)}/100 | 5d ${fmtSigned(sc.stress_slope_5d, 1)})`;
      ovReg.className = `frm-regime-pill ${reg}`;
    }
    if ($("ov-l0-scale")) $("ov-l0-scale").textContent = `${fmtNum(sc.global_position_scale, 2, "x")}`;
    if ($("ov-l0-spy")) $("ov-l0-spy").textContent = fmtNum(km.spy_garch_evt_es_975_pct, 2, "%");
    if ($("ov-l0-vix")) $("ov-l0-vix").textContent = `${fmtNum(km.vix_term_ratio, 3)} (VIX ${fmtNum(km.vix_level, 2)})`;
    if ($("ov-l0-hy")) $("ov-l0-hy").textContent = fmtNum(km.hy_oas_pct, 2, "%");
    if ($("ov-l0-liq")) $("ov-l0-liq").textContent = km.fed_net_liquidity_bn != null ? `$${Number(km.fed_net_liquidity_bn).toLocaleString("en-US", { maximumFractionDigits: 1 })}B` : "--";
  }

  function renderHeroAndBuckets() {
    const t = rState.terminal;
    if (!t || !t.model) return;
    const m = t.model;
    const meta = m.meta || {};
    const sc = m.shared_core || {};
    const gov = m.governance || {};

    const sub = $("frm-hero-meta");
    if (sub) {
      const range = meta.start_date && meta.end_date ? `${meta.start_date} → ${meta.end_date} (${meta.row_count_prices || 0}d)` : "待同步全量历史";
      sub.textContent = `Snapshot #${meta.snapshot_hash || "--"} | ${range} | Mode: ${meta.data_mode || m.source || "--"} | Source: ${m.source || "--"}`;
    }

    const trustBtn = $("btn-frm-trust");
    if (trustBtn) {
      const ts = sc.data_trust_status || "UNINITIALIZED";
      trustBtn.textContent = `DATA TRUST: ${ts}`;
      trustBtn.style.borderColor = ts === "VERIFIED_LIVE" ? "#10b981" : "#f59e0b";
      trustBtn.style.color = ts === "VERIFIED_LIVE" ? "#34d399" : "#fbbf24";
    }

    const modelsBtn = $("btn-frm-sr26-models");
    if (modelsBtn) {
      modelsBtn.textContent = `SR 26-2 模型台账 (${gov.models_count || 0})`;
    }

    // 历史快照回放下拉框
    const replaySel = $("risk-replay-select");
    if (replaySel) {
      const snaps = (t.archived_snapshots && t.archived_snapshots.snapshots) || [];
      const curVal = rState.replaySnapshotId ? String(rState.replaySnapshotId) : "";
      replaySel.innerHTML = `<option value="">实时态 (:8703 Live)</option>` + snaps.map((s) =>
        `<option value="${s.id}">回放 #${s.id} · ${esc((s.observed_cst || "").slice(5, 16))} · ${esc(s.regime)} (${fmtNum(s.composite_stress_score, 1)})</option>`
      ).join("");
      replaySel.value = curVal;
    }

    // 警告条
    const warnEl = $("frm-warnings-bar");
    if (warnEl) {
      const warns = t.warnings || [];
      if (warns.length > 0) {
        warnEl.textContent = `⚠ 降级提示：${warns.join("；")}`;
        warnEl.classList.remove("hidden");
      } else if (rState.replaySnapshotId) {
        warnEl.textContent = `🕒 当前处于历史快照回放模式（Snapshot #${rState.replaySnapshotId}），全页面 7 个子面板及 10 席投影均已锁定至该历史截面。`;
        warnEl.classList.remove("hidden");
      } else {
        warnEl.classList.add("hidden");
      }
    }

    // 体制横幅
    const reg = sc.regime || "UNKNOWN";
    const regPill = $("frm-regime-pill");
    if (regPill) {
      regPill.className = `frm-regime-pill ${reg}`;
      regPill.textContent = `REGIME: ${reg} (${fmtNum(sc.composite_stress_score, 1)}/100 | 5d ${fmtSigned(sc.stress_slope_5d, 1)})`;
    }
    if ($("frm-regime-headline")) {
      $("frm-regime-headline").textContent = sc.headline_summary || "全栈共享 L0 风险态势底座已加载。";
    }
    if ($("frm-regime-scale")) {
      const halt = sc.trading_halt_recommended ? " · ⚠ 建议停机" : " · 放行受控";
      $("frm-regime-scale").textContent = `全局仓位乘数 ${fmtNum(sc.global_position_scale, 2, "x")}${halt}`;
    }

    // 8 张核心 KPI 卡（1:1 对齐截图）
    const kpiBox = $("frm-kpi-grid-8");
    if (kpiBox) {
      const kpis = m.kpi_8 || [];
      kpiBox.innerHTML = kpis.map((k) => `
        <div class="frm-kpi-tile" title="${esc(k.sub || "")}">
          <div class="frm-kpi-label">${esc(k.label)}</div>
          <div class="frm-kpi-val ${esc(k.tone || "")}">${esc(k.display)}</div>
          <div class="frm-kpi-sub">${esc(k.sub || "")}</div>
        </div>
      `).join("");
    }

    // 6 大资产桶通用风险总闸（可点击联动筛选 Tab 1 顶点）
    const bGrid = $("l0-bucket-grid");
    if (bGrid) {
      const gates = sc.bucket_risk_gates || [];
      if (gates.length > 0) {
        bGrid.innerHTML = gates.map((g) => {
          const scNum = Number(g.bucket_position_scale ?? 1);
          const cls = g.bucket_halt_recommended || scNum <= 0.25 ? "danger" : (scNum <= 0.6 ? "warn" : "");
          const act = rState.bucketFilter === g.bucket ? "active-bucket" : "";
          return `
            <button type="button" class="bucket-card clickable ${cls} ${act}" data-bucket="${esc(g.bucket)}" style="text-align:left;">
              <div class="bucket-title">${esc(g.bucket)}</div>
              <div class="bucket-scale">${scNum.toFixed(2)}x</div>
              <div class="bucket-meta">均 ES ${fmtNum(g.avg_es_1d_pct, 2, "%")} · 最大 ${fmtNum(g.max_es_1d_pct, 2, "%")}</div>
              <div class="bucket-meta">${g.asset_count || 0} 顶点 · ${g.bucket_halt_recommended ? "⚠ 建议禁行" : "✓ 受控放行"}</div>
            </button>
          `;
        }).join("");
        bGrid.querySelectorAll("[data-bucket]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const b = btn.dataset.bucket;
            rState.bucketFilter = rState.bucketFilter === b ? "ALL" : b;
            renderHeroAndBuckets();
            if (rState.activeTab !== "TAIL") switchRiskTab("TAIL");
            else renderTailTab();
          });
        });
      } else {
        bGrid.innerHTML = `<div class="card-sub" style="grid-column:1/-1;">暂无 6 大资产桶风险闸门数据，请点击右上角「增量归档」拉取最新数据。</div>`;
      }
    }
  }

  function renderActiveTab() {
    switch (rState.activeTab) {
      case "TAIL": renderTailTab(); break;
      case "CONTAGION": renderContagionTab(); break;
      case "CREDIT": renderCreditTab(); break;
      case "SANDBOX": renderSandboxTab(); break;
      case "HISTORY": renderHistoryTab(); break;
      case "SEATS": renderSeatsTab(); break;
      case "SECURITY": renderSecurityTab(); break;
      default: break;
    }
  }

  /* ==================== Tab 1: 全球尾部与流动性期限 (GARCH-EVT / FRTB) ==================== */
  function renderTailTab() {
    const verticesAll = (rState.terminal?.model?.vertices) || [];
    const filterSel = $("tail-bucket-filter");
    if (filterSel && filterSel.value !== rState.bucketFilter) filterSel.value = rState.bucketFilter;

    let rows = verticesAll.filter((v) => rState.bucketFilter === "ALL" || v.asset_bucket === rState.bucketFilter);
    const sortBy = rState.vertexSort;
    if (sortBy === "evt_es") rows = [...rows].sort((a, b) => (b.garch_evt_es_pct || 0) - (a.garch_evt_es_pct || 0));
    else if (sortBy === "frtb") rows = [...rows].sort((a, b) => (b.frtb_lh_es_pct || 0) - (a.frtb_lh_es_pct || 0));
    else if (sortBy === "gap") rows = [...rows].sort((a, b) => (b.tail_gap_bps || 0) - (a.tail_gap_bps || 0));
    else if (sortBy === "hill") rows = [...rows].sort((a, b) => (a.hill_tail_index || 99) - (b.hill_tail_index || 99));

    const cnt = $("tail-vertex-count");
    if (cnt) cnt.textContent = `显示 ${rows.length} / ${verticesAll.length} 个全球跨资产风险顶点`;

    renderTailBarChart(rows);

    const tbody = $("tail-matrix-tbody");
    if (!tbody) return;
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="14" class="card-sub">暂无顶点尾部数据（请确认 Global FRM :8703 在线或点击同步）。</td></tr>`;
      return;
    }
    tbody.innerHTML = rows.map((v) => {
      const gapCls = (v.tail_gap_bps || 0) >= 80 ? "color:#dc2626;font-weight:700;" : ((v.tail_gap_bps || 0) >= 40 ? "color:#b45309;font-weight:600;" : "");
      const hillCls = (v.hill_tail_index != null && v.hill_tail_index < 2.5) ? "color:#b45309;font-weight:700;" : "";
      const stCls = v.nmrf_warning ? "amber" : (v.model_status === "ACTIVE" ? "green" : "amber");
      return `
        <tr class="clickable-row" data-vertex="${esc(v.symbol)}" title="点击查看 ${esc(v.symbol)} 完整诊断与历史演化">
          <td class="mono"><strong>${esc(v.symbol)}</strong></td>
          <td>${esc(v.name)} <span class="badge mono" style="font-size:10px;">${esc(v.category)}</span></td>
          <td class="mono"><span class="badge blue">${v.liquidity_horizon_days}d</span></td>
          <td class="mono">${fmtNum(v.cond_volatility_1d_pct, 2, "%")}</td>
          <td class="mono">${fmtNum(v.ewma_es_pct, 2, "%")}</td>
          <td class="mono" style="color:#d97706;font-weight:700;">${fmtNum(v.garch_evt_es_pct, 2, "%")}</td>
          <td class="mono" style="${gapCls}">${fmtSigned(v.tail_gap_bps, 0, " bps")}</td>
          <td class="mono" style="color:#dc2626;font-weight:700;">${fmtNum(v.frtb_lh_es_pct, 2, "%")}</td>
          <td class="mono">${fmtNum(v.gpd_xi, 3)}</td>
          <td class="mono">${fmtNum(v.skewness, 2)}</td>
          <td class="mono">${fmtNum(v.excess_kurtosis, 1)}</td>
          <td class="mono" style="${hillCls}">${fmtNum(v.hill_tail_index, 2)}</td>
          <td class="mono">${fmtNum(v.leverage_corr, 2)}</td>
          <td><span class="badge ${stCls}">${v.nmrf_warning ? "NMRF" : esc(v.model_status)}</span></td>
        </tr>
      `;
    }).join("");

    tbody.querySelectorAll("tr[data-vertex]").forEach((tr) => {
      tr.addEventListener("click", () => openVertexDetailDialog(tr.dataset.vertex));
    });
  }

  function renderTailBarChart(rows) {
    const svg = $("tail-bar-svg");
    if (!svg) return;
    const W = 980, H = 296, padL = 46, padR = 16, padT = 24, padB = 40;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    if (!rows.length) {
      svg.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" fill="#94a3b8" font-size="13">暂无跨资产尾部柱状图数据</text>`;
      return;
    }
    const maxVal = Math.max(50, ...rows.map((r) => Math.max(r.ewma_es_pct || 0, r.garch_evt_es_pct || 0, r.frtb_lh_es_pct || 0) * 1.1));
    const yMax = Math.ceil(maxVal / 10) * 10;
    const yFor = (val) => padT + plotH * (1 - Math.max(0, Number(val || 0)) / yMax);

    let html = "";
    for (let tick = 0; tick <= yMax; tick += Math.max(10, Math.round(yMax / 5))) {
      const y = yFor(tick).toFixed(1);
      html += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#1e293b" stroke-width="1"/>`;
      html += `<text x="${padL - 8}" y="${Number(y) + 4}" text-anchor="end" fill="#94a3b8" font-size="10.5" font-family="ui-monospace,monospace">${tick}%</text>`;
    }

    const groupW = plotW / rows.length;
    const barW = Math.max(3, Math.min(11, (groupW - 8) / 3));
    rows.forEach((r, idx) => {
      const cx = padL + idx * groupW + groupW / 2;
      const vals = [
        { v: r.ewma_es_pct || 0, color: "#38bdf8", dx: -barW * 1.1 },
        { v: r.garch_evt_es_pct || 0, color: "#f97316", dx: 0 },
        { v: r.frtb_lh_es_pct || 0, color: "#ef4444", dx: barW * 1.1 },
      ];
      vals.forEach((b) => {
        const y = yFor(b.v);
        const bh = Math.max(1, padT + plotH - y);
        html += `<rect x="${(cx + b.dx - barW / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="1.5" fill="${b.color}" />`;
      });
      html += `<text x="${cx.toFixed(1)}" y="${H - 14}" text-anchor="middle" fill="#cbd5e1" font-size="10" font-family="ui-monospace,monospace">${esc(r.symbol)}</text>`;
      html += `<rect class="tail-bar-hit" data-idx="${idx}" x="${(padL + idx * groupW).toFixed(1)}" y="${padT}" width="${groupW.toFixed(1)}" height="${plotH + 26}" fill="transparent" style="cursor:pointer;" />`;
    });
    svg.innerHTML = html;

    svg.querySelectorAll(".tail-bar-hit").forEach((el) => {
      const r = rows[Number(el.dataset.idx)];
      el.addEventListener("mousemove", (ev) => {
        showTooltip(ev, `
          <strong>${esc(r.symbol)} · ${esc(r.name)}</strong><br/>
          类别：${esc(r.category)} · FRTB LH：<strong>${r.liquidity_horizon_days}d</strong><br/>
          正态 EWMA 97.5% ES：${fmtNum(r.ewma_es_pct, 2, "%")}<br/>
          条件 GARCH-EVT ES：<strong style="color:#fb923c;">${fmtNum(r.garch_evt_es_pct, 2, "%")}</strong>（缺口 ${fmtSigned(r.tail_gap_bps, 0, " bps")}）<br/>
          FRTB LH 调整 ES：<strong style="color:#f87171;">${fmtNum(r.frtb_lh_es_pct, 2, "%")}</strong><br/>
          GPD ξ：${fmtNum(r.gpd_xi, 3)} · Hill α：${fmtNum(r.hill_tail_index, 2)}（点击看历史）
        `);
      });
      el.addEventListener("mouseleave", hideTooltip);
      el.addEventListener("click", () => {
        hideTooltip();
        openVertexDetailDialog(r.symbol);
      });
    });
  }

  async function openVertexDetailDialog(symbol) {
    const v = ((rState.terminal?.model?.vertices) || []).find((x) => x.symbol === symbol);
    if (!v) return;
    let histHtml = `<div class="card-sub">正在读取 ${esc(symbol)} 在 PostgreSQL 中的日频尾部历史演化...</div>`;
    const renderBody = (hHtml) => `
      <div class="grid-4">
        <div class="seat-slice-card"><div class="seat-slice-title">1D GARCH-EVT ES</div><div class="mono" style="font-size:18px;font-weight:700;color:#d97706;">${fmtNum(v.garch_evt_es_pct, 2, "%")}</div><div class="card-sub">EWMA ${fmtNum(v.ewma_es_pct, 2, "%")} · 缺口 ${fmtSigned(v.tail_gap_bps, 0, " bps")}</div></div>
        <div class="seat-slice-card"><div class="seat-slice-title">FRTB LH-ES (${v.liquidity_horizon_days}d)</div><div class="mono" style="font-size:18px;font-weight:700;color:#dc2626;">${fmtNum(v.frtb_lh_es_pct, 2, "%")}</div><div class="card-sub">GPD ξ=${fmtNum(v.gpd_xi, 3)} · ES/VaR=${fmtNum(v.es_to_var_ratio, 2)}</div></div>
        <div class="seat-slice-card"><div class="seat-slice-title">Rama Cont 典型化事实</div><div class="mono" style="font-size:13px;">Hill α=${fmtNum(v.hill_tail_index, 2)} · 峰度=${fmtNum(v.excess_kurtosis, 1)}</div><div class="card-sub">偏度 ${fmtNum(v.skewness, 2)} · 杠杆相关 ${fmtNum(v.leverage_corr, 2)}</div></div>
        <div class="seat-slice-card"><div class="seat-slice-title">数据质量与 NMRF</div><div class="mono" style="font-size:13px;">样本 ${v.observations || 0}d · 停滞 ${v.stale_zero_return_days || 0}d</div><div class="card-sub">修复跳变 ${v.glitches_repaired || 0} · NMRF ${v.nmrf_warning ? "⚠ 预警" : "✓ 正常"}</div></div>
      </div>
      <div>
        <h3 style="margin:4px 0 8px;font-size:13px;">PostgreSQL 日频历史演化 (global_risk_vertex_history)</h3>
        ${hHtml}
      </div>
    `;
    openDetailDialog(`风险顶点详情：${v.symbol} (${v.name})`, renderBody(histHtml));
    try {
      const h = await host().apiFetch(`/api/risk-model/vertex/${encodeURIComponent(symbol)}/history?days=180`);
      const hrows = h.rows || [];
      if (!hrows.length) {
        histHtml = `<div class="card-sub">尚未在 global_risk_vertex_history 积累历史行（点击顶部「增量归档」后将按日持续记录）。</div>`;
      } else {
        histHtml = `
          <div class="data-table-wrap" tabindex="0" role="region" aria-label="${esc(symbol)} 历史尾部表">
            <table class="data-table">
              <thead><tr><th>观测日</th><th>1D 波动率</th><th>EWMA ES</th><th>GARCH-EVT ES</th><th>正态缺口</th><th>FRTB LH-ES</th><th>GPD ξ</th><th>Hill α</th><th>快照</th></tr></thead>
              <tbody>
                ${hrows.slice(-30).reverse().map((r) => `
                  <tr>
                    <td class="mono">${esc(r.ref_date)}</td>
                    <td class="mono">${fmtNum(r.cond_volatility_1d, 2, "%")}</td>
                    <td class="mono">${fmtNum(r.ewma_es_975, 2, "%")}</td>
                    <td class="mono"><strong>${fmtNum(r.garch_evt_es_975, 2, "%")}</strong></td>
                    <td class="mono">${fmtSigned(r.tail_gap_bps, 0, " bps")}</td>
                    <td class="mono">${fmtNum(r.frtb_lh_es_975, 2, "%")}</td>
                    <td class="mono">${fmtNum(r.gpd_xi, 3)}</td>
                    <td class="mono">${fmtNum(r.hill_tail_index, 2)}</td>
                    <td class="mono">${esc(String(r.snapshot_hash || "").slice(0, 10))}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        `;
      }
      $("risk-detail-body").innerHTML = renderBody(histHtml);
    } catch (err) {
      $("risk-detail-body").innerHTML = renderBody(`<div class="card-sub">读取顶点历史失败: ${esc(err.message)}</div>`);
    }
  }

  /* ==================== Tab 2: 跨市场传染与矩阵降噪 ==================== */
  function renderContagionTab() {
    const c = rState.terminal?.model?.contagion || {};
    const syms = c.symbols || [];
    if ($("ctg-shrinkage")) $("ctg-shrinkage").textContent = fmtNum(c.shrinkage_delta, 4);
    if ($("ctg-cond")) $("ctg-cond").textContent = `${fmtNum(c.sample_condition_number, 1)} → ${fmtNum(c.shrunk_condition_number, 1)}`;
    if ($("ctg-dof")) $("ctg-dof").textContent = fmtNum(c.estimated_t_dof, 2);
    if ($("ctg-abs")) {
      const ar = c.absorption_ratio_current != null ? (Number(c.absorption_ratio_current) <= 1.5 ? Number(c.absorption_ratio_current) * 100 : Number(c.absorption_ratio_current)) : null;
      $("ctg-abs").textContent = `${fmtNum(ar, 1, "%")} (z=${fmtSigned(c.absorption_ratio_zscore, 2)})`;
    }

    renderMatrixHeatmap("ctg-corr-svg", syms, c.shrunk_corr_matrix || [], "corr");
    renderMatrixHeatmap("ctg-tail-svg", syms, c.tail_dep_matrix || [], "tail");
    renderSimpleLineSvg(
      "ctg-abs-svg",
      c.absorption_history_dates || [],
      [{
        name: "PCA 全球吸收率 (%)",
        color: "#38bdf8",
        values: (c.absorption_history_values || []).map((x) => (Number(x) <= 1.5 ? Number(x) * 100 : Number(x))),
      }],
      { yUnit: "%", dark: true }
    );

    const tbody = $("ctg-pairs-tbody");
    const pairs = c.key_contagion_pairs || [];
    if (tbody) {
      tbody.innerHTML = pairs.length ? pairs.map((p) => `
        <tr>
          <td class="mono"><strong>${esc(p.pair || `${p.asset_a}/${p.asset_b}`)}</strong></td>
          <td class="mono">${fmtNum(p.linear_corr, 3)}</td>
          <td class="mono" style="color:${Number(p.tail_dep_lambda) >= 0.35 ? "#dc2626;font-weight:700;" : "inherit"}">${fmtNum(p.tail_dep_lambda, 3)}</td>
          <td class="mono">${fmtSigned(p.contagion_spread, 3)}</td>
          <td><span class="badge ${Number(p.tail_dep_lambda) >= 0.35 ? "red" : (Number(p.tail_dep_lambda) >= 0.25 ? "amber" : "green")}">${Number(p.tail_dep_lambda) >= 0.35 ? "高传染共振" : (Number(p.tail_dep_lambda) >= 0.25 ? "关注" : "低耦合")}</span></td>
        </tr>
      `).join("") : `<tr><td colspan="5" class="card-sub">暂无传染对数据</td></tr>`;
    }
  }

  function renderMatrixHeatmap(svgId, syms, matrix, mode) {
    const svg = $(svgId);
    if (!svg) return;
    const n = syms.length;
    if (!n || !Array.isArray(matrix) || !matrix.length) {
      svg.innerHTML = `<text x="240" y="120" text-anchor="middle" fill="#94a3b8" font-size="12">暂无矩阵数据</text>`;
      return;
    }
    const cell = 18;
    const padL = 44, padT = 44;
    const sizeW = padL + n * cell + 8;
    const sizeH = padT + n * cell + 8;
    svg.setAttribute("viewBox", `0 0 ${sizeW} ${sizeH}`);

    const colorFor = (v) => {
      const x = Number(v || 0);
      if (mode === "corr") {
        if (x >= 0) {
          const a = Math.min(1, x);
          return `rgba(56, 189, 248, ${(0.12 + a * 0.82).toFixed(2)})`;
        }
        const a = Math.min(1, -x);
        return `rgba(249, 115, 22, ${(0.12 + a * 0.82).toFixed(2)})`;
      }
      const a = Math.max(0, Math.min(1, x));
      return `rgba(239, 68, 68, ${(0.08 + a * 0.88).toFixed(2)})`;
    };

    let html = "";
    syms.forEach((s, i) => {
      const xy = padL + i * cell + cell / 2;
      html += `<text x="${xy}" y="${padT - 6}" text-anchor="start" transform="rotate(-55 ${xy} ${padT - 6})" fill="#cbd5e1" font-size="8.5" font-family="ui-monospace,monospace">${esc(s)}</text>`;
      html += `<text x="${padL - 5}" y="${padT + i * cell + cell * 0.72}" text-anchor="end" fill="#cbd5e1" font-size="8.5" font-family="ui-monospace,monospace">${esc(s)}</text>`;
    });
    for (let r = 0; r < n; r++) {
      const row = matrix[r] || [];
      for (let col = 0; col < n; col++) {
        const val = row[col] ?? 0;
        html += `<rect class="hm-cell" data-r="${r}" data-c="${col}" data-v="${val}" x="${padL + col * cell}" y="${padT + r * cell}" width="${cell - 1}" height="${cell - 1}" rx="1.5" fill="${colorFor(val)}" />`;
      }
    }
    svg.innerHTML = html;
    svg.querySelectorAll(".hm-cell").forEach((cellEl) => {
      cellEl.addEventListener("mousemove", (ev) => {
        const a = syms[Number(cellEl.dataset.r)];
        const b = syms[Number(cellEl.dataset.c)];
        const v = Number(cellEl.dataset.v);
        const lbl = mode === "corr" ? "Ledoit-Wolf 线性相关 ρ" : "Student t-Copula 下尾 λ_L";
        showTooltip(ev, `<strong>${esc(a)} × ${esc(b)}</strong><br/>${lbl}：<strong>${v.toFixed(3)}</strong>`);
      });
      cellEl.addEventListener("mouseleave", hideTooltip);
    });
  }

  /* ==================== Tab 3: G4 流动性 · SEC 个股/AI 重债信用雷达 ==================== */
  function renderCreditTab() {
    const cr = rState.terminal?.model?.credit_liquidity || {};
    const wl = rState.terminal?.model?.credit_watchlist || [];

    if ($("cr-10y2y")) $("cr-10y2y").textContent = fmtNum(cr.spread_10y_2y_bps, 1, " bps");
    if ($("cr-sofr")) $("cr-sofr").textContent = fmtNum(cr.sofr_effr_spread_bps, 1, " bps");
    if ($("cr-btp")) $("cr-btp").textContent = fmtNum(cr.btp_bund_spread_bps, 1, " bps");
    if ($("cr-swpt")) $("cr-swpt").textContent = cr.fed_cb_swaps_mn != null ? `$${Number(cr.fed_cb_swaps_mn).toLocaleString()}M` : "--";
    if ($("cr-simm")) $("cr-simm").textContent = `${fmtNum(cr.simm_margin_squeeze_score, 1)} / 100`;
    if ($("cr-wwr")) $("cr-wwr").textContent = fmtNum(cr.wrong_way_risk_corr_60d, 3);

    renderSimpleLineSvg(
      "cr-curve-svg",
      cr.yield_curve_tenors || [],
      [
        { name: "当前曲线 (%)", color: "#38bdf8", values: cr.yield_curve_current || [] },
        { name: "1个月前 (%)", color: "#94a3b8", values: cr.yield_curve_1m_ago || [], dashed: true },
      ],
      { yUnit: "%", dark: true }
    );

    renderSimpleLineSvg(
      "cr-liq-svg",
      cr.history_dates || [],
      [
        { name: "US HY OAS (%)", color: "#f97316", values: cr.hy_oas_history_pct || [] },
        { name: "KRE 违约距离 DD", color: "#34d399", values: cr.kre_dd_history || [] },
      ],
      { yUnit: "", dark: true }
    );

    const sovBody = $("cr-sovereign-tbody");
    if (sovBody) {
      const sov = cr.global_sovereign_10y || [];
      sovBody.innerHTML = sov.length ? sov.map((s) => `
        <tr>
          <td><strong>${esc(s.country)}</strong></td>
          <td class="mono">${esc(s.tenor)}</td>
          <td class="mono">${fmtNum(s.yield_pct, 2, "%")}</td>
          <td class="mono">${fmtSigned(s.spread_vs_us10y_bps, 1, " bps")}</td>
        </tr>
      `).join("") : `<tr><td colspan="4" class="card-sub">暂无 G4 主权曲线数据</td></tr>`;
    }

    const mertonBody = $("cr-merton-tbody");
    if (mertonBody) {
      const ms = cr.merton_sectors || [];
      mertonBody.innerHTML = ms.length ? ms.map((m) => `
        <tr>
          <td class="mono"><strong>${esc(m.symbol)}</strong></td>
          <td>${esc(m.sector_name)}</td>
          <td class="mono">${fmtNum((m.equity_vol_ann || 0) * 100, 1, "%")}</td>
          <td class="mono">${fmtNum((m.implied_asset_vol || 0) * 100, 1, "%")}</td>
          <td class="mono"><strong>${fmtNum(m.distance_to_default, 2)}</strong></td>
          <td class="mono">${fmtNum(m.implied_pd_1y_pct, 2, "%")}</td>
          <td class="mono">${fmtSigned(m.dd_1y_change, 2)}</td>
          <td><span class="badge ${m.warning_level === "NORMAL" || m.warning_level === "SAFE" ? "green" : (m.warning_level === "WATCH" ? "amber" : "red")}">${esc(m.warning_level)}</span></td>
        </tr>
      `).join("") : `<tr><td colspan="8" class="card-sub">暂无 Merton 板块违约距离数据</td></tr>`;
    }

    const wlBody = $("cr-watchlist-tbody");
    if (wlBody) {
      wlBody.innerHTML = wl.length ? wl.map((w) => `
        <tr>
          <td class="mono"><strong>${esc(w.symbol)}</strong></td>
          <td>${esc(w.company_name)}</td>
          <td class="mono">${esc(w.sector)}</td>
          <td class="mono">${w.total_broad_debt_bn != null ? `$${fmtNum(w.total_broad_debt_bn, 1)}B` : "--"}</td>
          <td class="mono">${fmtNum(w.fcf_to_debt_pct, 1, "%")}</td>
          <td class="mono">${fmtNum(w.interest_coverage, 1, "x")}</td>
          <td class="mono">${fmtNum(w.jump_distance_to_default, 2)}</td>
          <td class="mono" style="color:${(w.pd_5y_pct || 0) >= 5 ? "#dc2626;font-weight:700;" : "inherit"}">${fmtNum(w.pd_5y_pct, 2, "%")}</td>
          <td class="mono">${fmtNum(w.synthetic_5y_cds_bps, 0, " bps")}</td>
          <td><span class="badge ${String(w.implied_rating || "").startsWith("A") ? "green" : (String(w.implied_rating || "").startsWith("B") ? "amber" : "red")}">${esc(w.implied_rating || "--")}</span></td>
          <td><span class="badge ${w.status === "OK" ? "green" : "amber"}">${esc(w.status || "--")}</span></td>
        </tr>
      `).join("") : `<tr><td colspan="11" class="card-sub">暂无 SEC EDGAR 重点信用雷达列表</td></tr>`;
    }
  }

  async function lookupSingleNameCredit() {
    const input = $("credit-lookup-symbol");
    const out = $("credit-lookup-result");
    if (!input || !out) return;
    const sym = (input.value || "").trim().toUpperCase();
    if (!/^[A-Z0-9.\-]{1,12}$/.test(sym)) {
      out.innerHTML = `<span class="badge red">请输入合法美股代码（如 NVDA / ORCL / MSFT）</span>`;
      return;
    }
    out.innerHTML = `<span class="card-sub">正在通过 SEC EDGAR XBRL + 期权隐含波动实时测算 ${esc(sym)}...</span>`;
    try {
      const w = await host().apiFetch(`/api/risk-model/credit/${encodeURIComponent(sym)}`);
      out.innerHTML = `
        <div class="seat-slice-card" style="margin-top:8px;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong>${esc(w.symbol)} · ${esc(w.company_name || sym)} (${esc(w.sector || "--")})</strong>
            <span class="badge ${w.status === "OK" ? "green" : "amber"}">隐含评级 ${esc(w.implied_rating || "--")} · ${esc(w.status || "--")}</span>
          </div>
          <div class="mono" style="font-size:12px;margin-top:6px;">
            广义含租赁总债 $${fmtNum(w.total_broad_debt_bn, 1)}B · FCF/Debt ${fmtNum(w.fcf_to_debt_pct, 1, "%")} · 利息保障 ${fmtNum(w.interest_coverage, 1, "x")} · 跳跃 DD ${fmtNum(w.jump_distance_to_default, 2)} · 5Y PD ${fmtNum(w.pd_5y_pct, 2, "%")} · 合成 5Y CDS ${fmtNum(w.synthetic_5y_cds_bps, 0, " bps")}
          </div>
          ${w.status_reason ? `<div class="card-sub" style="margin-top:4px;">状态说明：${esc(w.status_reason)}</div>` : ""}
        </div>
      `;
    } catch (err) {
      out.innerHTML = `<span class="badge red">查询失败: ${esc(err.message)}</span>`;
    }
  }

  /* ==================== Tab 4: CVaR 优化沙盒 · 前瞻冲击与 SR 26-2 回测 ==================== */
  function renderSandboxTab() {
    const pf = rState.customPortfolio || rState.terminal?.model?.portfolio_sandbox || {};
    const frtb = pf.frtb_risk || {};
    const cvar = pf.cvar_optimization || {};
    const bt = pf.sr26_2_backtest || {};

    // 渲染可编辑权重输入（仅首次或数据重置时填值）
    const wGrid = $("sandbox-weight-grid");
    if (wGrid && !wGrid.dataset.built) {
      const inW = cvar.input_weights || {};
      const allSyms = Object.keys(inW).length ? Object.keys(inW) : ((rState.terminal?.model?.vertices || []).slice(0, 12).map((v) => v.symbol));
      if (allSyms.length) {
        wGrid.dataset.built = "1";
        wGrid.innerHTML = allSyms.map((sym) => {
          const val = inW[sym] != null ? Number(inW[sym]).toFixed(2) : "0.00";
          return `
            <div class="sandbox-weight-item">
              <label for="sb-w-${esc(sym)}">${esc(sym)}</label>
              <input type="number" step="0.01" min="0" max="1" class="input mono sb-w-input" id="sb-w-${esc(sym)}" name="sb_w_${esc(sym)}" data-sym="${esc(sym)}" value="${val}" />
            </div>
          `;
        }).join("");
      }
    }

    if ($("sb-es-evt")) $("sb-es-evt").textContent = fmtNum((frtb.es_1d_garch_evt_975 || 0) * 100, 2, "%");
    if ($("sb-es-frtb")) $("sb-es-frtb").textContent = fmtNum((frtb.es_frtb_lh_adjusted_975 || 0) * 100, 2, "%");
    if ($("sb-div")) $("sb-div").textContent = `${fmtNum(frtb.diversification_benefit_pct, 1, "%")} (LH×${fmtNum(frtb.liquidity_multiplier, 2)})`;
    if ($("sb-cvar-red")) $("sb-cvar-red").textContent = `-${fmtNum(cvar.cvar_reduction_pct, 1, "%")} (DSR ${fmtNum((cvar.deflated_sharpe_prob || 0) * 100, 1, "%")})`;

    // 优化前后权重对比
    const wBody = $("sb-weights-tbody");
    if (wBody) {
      const inW = cvar.input_weights || {};
      const optW = cvar.optimal_weights || {};
      const keys = Array.from(new Set([...Object.keys(inW), ...Object.keys(optW)]));
      wBody.innerHTML = keys.length ? keys.map((k) => {
        const a = Number(inW[k] || 0) * 100;
        const b = Number(optW[k] || 0) * 100;
        const d = b - a;
        return `
          <tr>
            <td class="mono"><strong>${esc(k)}</strong></td>
            <td class="mono">${a.toFixed(1)}%</td>
            <td class="mono"><strong>${b.toFixed(1)}%</strong></td>
            <td class="mono" style="color:${d > 0.5 ? "#059669" : (d < -0.5 ? "#dc2626" : "var(--text-muted)")}">${d >= 0 ? "+" : ""}${d.toFixed(1)}%</td>
          </tr>
        `;
      }).join("") : `<tr><td colspan="4" class="card-sub">暂无优化权重数据</td></tr>`;
    }

    const repBody = $("sb-replays-tbody");
    if (repBody) {
      const reps = cvar.stress_replays || [];
      repBody.innerHTML = reps.length ? reps.map((r) => `
        <tr>
          <td><strong>${esc(r.scenario_name)}</strong><div class="card-sub">${esc(r.description || "")}</div></td>
          <td class="mono">${fmtNum(r.current_cum_return_pct, 1, "%")}</td>
          <td class="mono" style="color:#059669;font-weight:700;">${fmtNum(r.optimized_cum_return_pct, 1, "%")}</td>
          <td class="mono" style="color:#dc2626;">${fmtNum(r.current_max_drawdown_pct, 1, "%")}</td>
          <td class="mono">${fmtNum(r.optimized_max_drawdown_pct, 1, "%")}</td>
        </tr>
      `).join("") : `<tr><td colspan="5" class="card-sub">暂无历史危机重演数据</td></tr>`;
    }

    const shBody = $("sb-shocks-tbody");
    if (shBody) {
      const shs = cvar.hypothetical_outcomes || [];
      shBody.innerHTML = shs.length ? shs.map((s) => `
        <tr>
          <td><strong>${esc(s.shock_name)}</strong><div class="card-sub">${esc(s.description || "")}</div></td>
          <td class="mono" style="color:#dc2626;">${fmtNum(s.current_pnl_pct, 2, "%")}</td>
          <td class="mono">${fmtNum(s.optimized_pnl_pct, 2, "%")}</td>
          <td class="mono" style="color:#059669;font-weight:700;">${fmtSigned(s.improvement_pct, 2, "%")}</td>
        </tr>
      `).join("") : `<tr><td colspan="4" class="card-sub">暂无前瞻反事实冲击数据</td></tr>`;
    }

    // SR 26-2 99% VaR 穿透回测
    if ($("sb-bt-summary")) {
      const ewCls = bt.ewma_traffic_light === "GREEN" ? "green" : (bt.ewma_traffic_light === "YELLOW" ? "amber" : "red");
      const evCls = bt.garch_evt_traffic_light === "GREEN" ? "green" : (bt.garch_evt_traffic_light === "YELLOW" ? "amber" : "red");
      $("sb-bt-summary").innerHTML = `
        近 <strong>${bt.window_days || 250}</strong> 交易日 (${fmtNum((bt.confidence_level || 0.99) * 100, 0, "%")} VaR)：
        EWMA 穿透 <strong>${bt.ewma_breaches ?? "--"}</strong> 次 (p=${fmtNum(bt.ewma_kupiec_pvalue, 3)}) <span class="badge ${ewCls}">${esc(bt.ewma_traffic_light || "--")}</span> ·
        GARCH-EVT 穿透 <strong>${bt.garch_evt_breaches ?? "--"}</strong> 次 (p=${fmtNum(bt.garch_evt_kupiec_pvalue, 3)}) <span class="badge ${evCls}">${esc(bt.garch_evt_traffic_light || "--")}</span>
      `;
    }
    renderSimpleLineSvg(
      "sb-bt-svg",
      bt.dates || [],
      [
        { name: "已实现日收益 (%)", color: "#94a3b8", values: bt.realized_pnl_pct || [] },
        { name: "EWMA 99% VaR 阈值 (%)", color: "#f97316", values: bt.ewma_var_threshold_pct || [], dashed: true },
        { name: "GARCH-EVT 99% VaR 阈值 (%)", color: "#38bdf8", values: bt.evt_var_threshold_pct || [] },
      ],
      { yUnit: "%", dark: true }
    );
  }

  async function runPortfolioSandbox() {
    const btn = $("btn-sandbox-run");
    const msg = $("sandbox-status-msg");
    const weights = {};
    document.querySelectorAll(".sb-w-input").forEach((inp) => {
      const v = Number(inp.value || 0);
      if (v > 0) weights[inp.dataset.sym] = v;
    });
    if (!Object.keys(weights).length) {
      if (msg) msg.textContent = "请至少为 1 个资产配置正权重";
      return;
    }
    if (btn) { btn.disabled = true; btn.textContent = "求解 CVaR 中..."; }
    if (msg) msg.textContent = "正在调用 :8703 Rockafellar-Uryasev 线性规划求解器...";
    try {
      const res = await host().apiFetch("/api/risk-model/portfolio/analyze", {
        method: "POST",
        body: JSON.stringify({
          weights,
          max_weight_cap: Number($("sb-max-cap").value || 0.35),
          num_trials: Number($("sb-num-trials").value || 25),
        }),
      });
      rState.customPortfolio = res;
      if (msg) msg.textContent = "求解完成 ✓（已记录审计日志）";
      renderSandboxTab();
    } catch (err) {
      if (msg) msg.textContent = `求解失败: ${err.message}`;
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "▶ 运行 CVaR 凸优化与回测"; }
    }
  }

  /* ==================== Tab 5: 历史记录与跨期对比 (PIT & Append-Only) ==================== */
  function updateExportCsvHref() {
    const el = $("link-l0-export-csv");
    if (!el) return;
    const h = rState.history;
    const qs = new URLSearchParams({
      days: String(h.days),
      regime: h.regime,
      start_date: h.startDate,
      end_date: h.endDate,
    });
    el.href = `/api/l0/history/export.csv?${qs.toString()}`;
  }

  function renderHistoryTab() {
    const hm = (rState.terminal?.db_summary?.history_meta) || {};
    const sm = (rState.terminal?.db_summary?.snapshot_meta) || {};
    const msnaps = (rState.terminal?.archived_snapshots) || {};

    if ($("hist-kpi-days")) $("hist-kpi-days").textContent = `${hm.total_days || 0} 天`;
    if ($("hist-kpi-range")) $("hist-kpi-range").textContent = hm.min_date ? `${hm.min_date} ~ ${hm.max_date}` : "待回补";
    if ($("hist-kpi-snaps")) $("hist-kpi-snaps").textContent = `${sm.total_snapshots || 0} 条`;
    if ($("hist-kpi-trans")) $("hist-kpi-trans").textContent = `体制跳变 ${sm.regime_transitions || 0} 次`;
    if ($("hist-kpi-modelsnaps")) $("hist-kpi-modelsnaps").textContent = `${msnaps.total || 0} 份`;

    // 4 档体制分布快捷筛选胶囊
    const pillBar = $("l0-regime-pills");
    if (pillBar) {
      const total = Number(hm.total_days || 0);
      const pct = (n) => (total > 0 ? `${((Number(n || 0) / total) * 100).toFixed(1)}%` : "0%");
      const items = [
        { k: "ALL", lbl: `全部 (${total}d)` },
        { k: "NORMAL", lbl: `NORMAL ${hm.normal_days || 0}d (${pct(hm.normal_days)})` },
        { k: "FRAGILE", lbl: `FRAGILE ${hm.fragile_days || 0}d (${pct(hm.fragile_days)})` },
        { k: "STRESS", lbl: `STRESS ${hm.stress_days || 0}d (${pct(hm.stress_days)})` },
        { k: "CRISIS", lbl: `CRISIS ${hm.crisis_days || 0}d (${pct(hm.crisis_days)})` },
      ];
      pillBar.innerHTML = items.map((it) => `
        <button type="button" class="regime-filter-pill ${rState.history.regime === it.k ? "active" : ""}" data-regpill="${it.k}">${it.lbl}</button>
      `).join("");
      pillBar.querySelectorAll("[data-regpill]").forEach((btn) => {
        btn.addEventListener("click", () => {
          rState.history.regime = btn.dataset.regpill;
          if ($("l0-filter-regime")) $("l0-filter-regime").value = rState.history.regime;
          loadHistoryData(0);
          renderHistoryTab();
        });
      });
    }

    loadHistoryData(rState.history.offset);
    loadSnapLogsData();
    loadModelSnapshotsData();
  }

  async function loadHistoryData(offset = 0) {
    const h = rState.history;
    h.offset = Math.max(0, offset);
    updateExportCsvHref();
    const qs = new URLSearchParams({
      days: String(h.days),
      regime: h.regime,
      start_date: h.startDate,
      end_date: h.endDate,
      limit: String(h.limit),
      offset: String(h.offset),
    });
    try {
      const d = await host().apiFetch(`/api/l0/history?${qs.toString()}`);
      h.total = Number(d.total || 0);
      h.rows = d.rows || [];
      h.chartSeries = d.chart_series || [];
      renderHistoryStressSvg(h.chartSeries);
      if ($("l0-table-count") && h.subTab === "pit") {
        $("l0-table-count").textContent = `共 ${h.total} 条因果日频记录`;
      }
      const tbody = $("l0-history-tbody");
      if (tbody) {
        if (!h.rows.length) {
          tbody.innerHTML = `<tr><td colspan="13" class="card-sub">当前筛选条件下暂无记录（请先点击「全量回补」拉取 2019–至今历史）。</td></tr>`;
        } else {
          tbody.innerHTML = h.rows.map((r, idx) => `
            <tr class="clickable-row" data-hidx="${idx}" title="点击查看 ${esc(r.ref_date)} 完整日频风控详情">
              <td class="mono">${esc(r.ref_date)}</td>
              <td class="mono" style="color:var(--text-muted);">${esc(r.release_time)}</td>
              <td><span class="badge ${regimeBadgeClass(r.regime)}">${esc(r.regime)}</span></td>
              <td class="mono"><strong>${fmtNum(r.composite_stress_score, 1)}</strong></td>
              <td class="mono">${fmtSigned(r.stress_slope_5d, 1)}</td>
              <td class="mono">${fmtNum(r.global_position_scale, 2, "x")}</td>
              <td class="mono">${fmtNum(r.spy_ewma_es_975_pct, 2, "%")}</td>
              <td class="mono">${fmtNum(r.vix_term_ratio, 3)}</td>
              <td class="mono">${fmtNum(r.move, 1)}</td>
              <td class="mono">${fmtNum(r.hy_oas_pct, 2, "%")}</td>
              <td class="mono">${fmtNum(r.fed_net_liq_bn, 1)}</td>
              <td class="mono">${fmtNum(r.absorption_ratio_pct, 1, "%")}</td>
              <td class="mono">${fmtNum(r.carry_unwind_score, 0)}</td>
            </tr>
          `).join("");
          tbody.querySelectorAll("tr[data-hidx]").forEach((tr) => {
            tr.addEventListener("click", () => {
              const row = h.rows[Number(tr.dataset.hidx)];
              if (!row) return;
              const buckets = row.bucket_scales && typeof row.bucket_scales === "object"
                ? Object.entries(row.bucket_scales).map(([k, v]) => `<span class="badge mono">${esc(k)}: ${fmtNum(v, 2, "x")}</span>`).join(" ")
                : `<span class="card-sub">无桶缩放明细</span>`;
              openDetailDialog(`日频因果风险详情 · ${row.ref_date} (${row.regime})`, `
                <div class="grid-4">
                  <div class="seat-slice-card"><div class="seat-slice-title">压力分 / 5d斜率</div><div class="mono"><strong>${fmtNum(row.composite_stress_score, 1)}</strong> (${fmtSigned(row.stress_slope_5d, 1)})</div></div>
                  <div class="seat-slice-card"><div class="seat-slice-title">全局仓位乘数</div><div class="mono"><strong>${fmtNum(row.global_position_scale, 2, "x")}</strong></div></div>
                  <div class="seat-slice-card"><div class="seat-slice-title">VIX / VIX3M / SKEW</div><div class="mono">VIX ${fmtNum(row.vix, 2)} · 比值 ${fmtNum(row.vix_term_ratio, 3)} · SKEW ${fmtNum(row.skew, 0)}</div></div>
                  <div class="seat-slice-card"><div class="seat-slice-title">流动性 / 信用 / SIMM</div><div class="mono">$${fmtNum(row.fed_net_liq_bn, 1)}B (${fmtSigned(row.fed_net_liq_4w_chg_pct, 2, "%")}) · SIMM ${fmtNum(row.simm_squeeze_score, 1)}</div></div>
                </div>
                <div class="seat-slice-card"><div class="seat-slice-title">6 大资产桶缩放乘数</div><div style="display:flex;flex-wrap:wrap;gap:6px;">${buckets}</div></div>
                <div class="card-sub mono">PIT 发布时刻：${esc(row.release_time)} · Snapshot #${esc(row.snapshot_hash || "--")}</div>
              `);
            });
          });
        }
      }
      const page = Math.floor(h.offset / h.limit) + 1;
      const totalPages = Math.max(1, Math.ceil(h.total / h.limit));
      if ($("l0-page-info")) $("l0-page-info").textContent = `第 ${page} / ${totalPages} 页（每页 ${h.limit} 条）`;
      if ($("btn-l0-prev")) $("btn-l0-prev").disabled = h.offset <= 0;
      if ($("btn-l0-next")) $("btn-l0-next").disabled = h.offset + h.limit >= h.total;
    } catch (err) {
      console.error("loadHistoryData failed:", err);
    }
  }

  function renderHistoryStressSvg(points) {
    const svg = $("l0-chart-svg");
    if (!svg) return;
    const W = 940, H = 230, padL = 44, padR = 16, padT = 16, padB = 28;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const yFor = (score) => padT + plotH * (1 - Math.max(0, Math.min(100, Number(score || 0))) / 100);
    const guides = [
      { v: 75, label: "75 CRISIS", color: "#ef4444" },
      { v: 55, label: "55 STRESS", color: "#f97316" },
      { v: 38, label: "38 FRAGILE", color: "#38bdf8" },
    ];
    let html = "";
    guides.forEach((g) => {
      const y = yFor(g.v).toFixed(1);
      html += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="${g.color}" stroke-dasharray="4 4" stroke-opacity="0.55" stroke-width="1"/>`;
      html += `<text x="4" y="${Number(y) + 3}" font-size="10" fill="${g.color}" font-family="ui-monospace,monospace">${g.v}</text>`;
    });
    html += `<line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="#334155" stroke-width="1"/>`;
    if (!points.length) {
      html += `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" font-size="13" fill="#94a3b8">暂无历史走势数据（请先执行全量历史回补）</text>`;
      svg.innerHTML = html;
      return;
    }
    const n = points.length;
    const xFor = (i) => (n === 1 ? padL + plotW / 2 : padL + (i / (n - 1)) * plotW);
    const polyPts = points.map((p, i) => `${xFor(i).toFixed(1)},${yFor(p.composite_stress_score).toFixed(1)}`).join(" ");
    const areaPts = `${xFor(0).toFixed(1)},${(padT + plotH).toFixed(1)} ${polyPts} ${xFor(n - 1).toFixed(1)},${(padT + plotH).toFixed(1)}`;
    html += `<polygon points="${areaPts}" fill="#38bdf8" fill-opacity="0.14"/>`;
    html += `<polyline points="${polyPts}" fill="none" stroke="#38bdf8" stroke-width="2" stroke-linejoin="round"/>`;
    const labelIdxs = n >= 4 ? [0, Math.floor(n / 3), Math.floor((2 * n) / 3), n - 1] : [0, n - 1];
    labelIdxs.forEach((idx, k) => {
      const anchor = k === 0 ? "start" : (k === labelIdxs.length - 1 ? "end" : "middle");
      html += `<text x="${xFor(idx).toFixed(1)}" y="${H - 6}" text-anchor="${anchor}" font-size="10" fill="#94a3b8" font-family="ui-monospace,monospace">${esc(points[idx].ref_date)}</text>`;
    });
    html += `<line id="l0-hover-line" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#fbbf24" stroke-dasharray="3 3" stroke-width="1" visibility="hidden"/>`;
    html += `<circle id="l0-hover-dot" cx="0" cy="0" r="4.5" fill="#fbbf24" stroke="#0f172a" stroke-width="1.5" visibility="hidden"/>`;
    html += `<rect id="l0-hover-overlay" x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="transparent" style="cursor:crosshair;"/>`;
    svg.innerHTML = html;

    const overlay = svg.querySelector("#l0-hover-overlay");
    const vline = svg.querySelector("#l0-hover-line");
    const vdot = svg.querySelector("#l0-hover-dot");
    if (overlay && vline && vdot) {
      overlay.addEventListener("mousemove", (ev) => {
        const rect = svg.getBoundingClientRect();
        const svgX = ((ev.clientX - rect.left) / rect.width) * W;
        const frac = Math.max(0, Math.min(1, (svgX - padL) / plotW));
        const idx = Math.round(frac * (n - 1));
        const p = points[idx];
        if (!p) return;
        const px = xFor(idx).toFixed(1);
        const py = yFor(p.composite_stress_score).toFixed(1);
        vline.setAttribute("x1", px);
        vline.setAttribute("x2", px);
        vline.setAttribute("visibility", "visible");
        vdot.setAttribute("cx", px);
        vdot.setAttribute("cy", py);
        vdot.setAttribute("visibility", "visible");
        showTooltip(ev, `
          <strong>${esc(p.ref_date)} · ${esc(p.regime)}</strong><br/>
          综合压力分：<strong>${fmtNum(p.composite_stress_score, 1)} / 100</strong><br/>
          全局仓位乘数：${fmtNum(p.global_position_scale, 2, "x")}<br/>
          VIX/3M：${fmtNum(p.vix_term_ratio, 3)} · MOVE：${fmtNum(p.move, 1)} · HY OAS：${fmtNum(p.hy_oas_pct, 2, "%")}
        `);
      });
      overlay.addEventListener("mouseleave", () => {
        vline.setAttribute("visibility", "hidden");
        vdot.setAttribute("visibility", "hidden");
        hideTooltip();
      });
    }
  }

  async function loadSnapLogsData() {
    try {
      const d = await host().apiFetch("/api/l0/snapshots?limit=100");
      rState.history.snapshots = d.snapshots || [];
      if ($("l0-table-count") && rState.history.subTab === "snaplog") {
        $("l0-table-count").textContent = `共 ${d.total || 0} 条只追加轻量快照留档`;
      }
      const tbody = $("l0-snapshots-tbody");
      if (!tbody) return;
      const snaps = rState.history.snapshots;
      tbody.innerHTML = snaps.length ? snaps.map((s, idx) => `
        <tr class="clickable-row" data-sidx="${idx}" title="点击查看快照 #${s.id} 停机理由与桶闸门明细">
          <td class="mono">#${s.id}</td>
          <td class="mono">${esc(s.observed_cst || "")}</td>
          <td class="mono">${esc(String(s.snapshot_hash || "").slice(0, 12))}</td>
          <td><span class="badge ${s.data_trust_status === "VERIFIED_LIVE" ? "green" : "amber"}">${esc(s.data_trust_status || "")}</span></td>
          <td>${s.regime_changed ? `<span class="badge red">跳变</span> ` : ""}${esc(s.prev_regime || "INIT")} → <span class="badge ${regimeBadgeClass(s.regime)}">${esc(s.regime)}</span></td>
          <td class="mono"><strong>${fmtNum(s.composite_stress_score, 1)}</strong></td>
          <td class="mono">${fmtNum(s.global_position_scale, 2, "x")}</td>
          <td>${s.trading_halt_recommended ? `<span class="badge red">建议停机</span>` : `<span class="badge green">正常放行</span>`}</td>
          <td class="mono">${esc(s.trigger_source || "")}</td>
        </tr>
      `).join("") : `<tr><td colspan="9" class="card-sub">暂无实盘快照留档记录</td></tr>`;

      tbody.querySelectorAll("tr[data-sidx]").forEach((tr) => {
        tr.addEventListener("click", () => {
          const s = snaps[Number(tr.dataset.sidx)];
          if (!s) return;
          openDetailDialog(`轻量只追加快照 #${s.id} (${s.regime})`, `
            <div class="card-sub mono">采集时间: ${esc(s.observed_cst)} · Hash: #${esc(s.snapshot_hash)} · 来源: ${esc(s.trigger_source)}</div>
            <div class="seat-slice-card"><div class="seat-slice-title">停机理由 (halt_reasons)</div><pre class="mono" style="margin:0;white-space:pre-wrap;">${esc(JSON.stringify(s.halt_reasons || [], null, 2))}</pre></div>
            <div class="seat-slice-card"><div class="seat-slice-title">6 桶风险闸门</div><pre class="mono" style="margin:0;max-height:220px;overflow:auto;">${esc(JSON.stringify(s.bucket_risk_gates || [], null, 2))}</pre></div>
            <div class="seat-slice-card"><div class="seat-slice-title">逐标的覆盖 (symbol_overrides)</div><pre class="mono" style="margin:0;max-height:220px;overflow:auto;">${esc(JSON.stringify(s.symbol_overrides || [], null, 2))}</pre></div>
          `);
        });
      });
    } catch (err) {
      console.error("loadSnapLogsData failed:", err);
    }
  }

  async function loadModelSnapshotsData() {
    try {
      const d = await host().apiFetch("/api/risk-model/snapshots?limit=60");
      const list = d.snapshots || [];
      rState.history.modelSnapshots = list;
      if ($("l0-table-count") && rState.history.subTab === "modelsnaps") {
        $("l0-table-count").textContent = `共 ${d.total || 0} 份全量风险模型快照`;
      }
      const leftSel = $("diff-left-id");
      const rightSel = $("diff-right-id");
      if (leftSel && rightSel) {
        const opts = list.map((s) => `<option value="${s.id}">#${s.id} · ${esc((s.observed_cst || "").slice(5, 16))} · ${esc(s.regime)} (${fmtNum(s.composite_stress_score, 1)})</option>`).join("");
        leftSel.innerHTML = opts || `<option value="">暂无快照</option>`;
        rightSel.innerHTML = opts || `<option value="">暂无快照</option>`;
        if (list.length >= 2) {
          leftSel.value = String(list[1].id);
          rightSel.value = String(list[0].id);
        }
      }
      const tbody = $("l0-modelsnaps-tbody");
      if (!tbody) return;
      tbody.innerHTML = list.length ? list.map((s) => `
        <tr>
          <td class="mono">#${s.id}</td>
          <td class="mono">${esc(s.observed_cst || "")}</td>
          <td class="mono">${esc(String(s.snapshot_hash || "").slice(0, 12))}</td>
          <td><span class="badge ${regimeBadgeClass(s.regime)}">${esc(s.regime)}</span></td>
          <td class="mono"><strong>${fmtNum(s.composite_stress_score, 1)}</strong> (${fmtSigned(s.stress_slope_5d, 1)})</td>
          <td class="mono">${fmtNum(s.global_position_scale, 2, "x")}</td>
          <td class="mono">${s.vertex_count || 0} 顶点 / ${s.watchlist_count || 0} 信用</td>
          <td class="mono">${esc(s.trigger_source || "")}</td>
          <td><button type="button" class="btn btn-sm btn-replay-snap" data-snapid="${s.id}">回放此截面</button></td>
        </tr>
      `).join("") : `<tr><td colspan="9" class="card-sub">尚未归档全量模型快照（点击顶部「增量归档」后自动生成）。</td></tr>`;

      tbody.querySelectorAll(".btn-replay-snap").forEach((btn) => {
        btn.addEventListener("click", () => {
          rState.replaySnapshotId = Number(btn.dataset.snapid);
          loadTerminal(false);
          loadSeatsData();
          switchRiskTab("TAIL");
        });
      });
    } catch (err) {
      console.error("loadModelSnapshotsData failed:", err);
    }
  }

  async function runSnapshotDiff() {
    const leftId = Number($("diff-left-id")?.value || 0);
    const rightId = Number($("diff-right-id")?.value || 0);
    const box = $("diff-result-box");
    if (!box) return;
    if (!leftId || !rightId) {
      box.innerHTML = `<div class="card-sub">至少需要 2 份已归档全量模型快照方可对比。</div>`;
      return;
    }
    box.innerHTML = `<div class="card-sub">正在计算快照 #${leftId} → #${rightId} 跨期差异...</div>`;
    try {
      const df = await host().apiFetch(`/api/risk-model/snapshots/diff?left_id=${leftId}&right_id=${rightId}`);
      box.innerHTML = `
        <div class="seat-slice-card" style="margin-top:10px;">
          <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:8px;">
            <strong>跨期对比：#${df.left_id} (${esc(df.left_cst)}) → #${df.right_id} (${esc(df.right_cst)})</strong>
            <span class="badge ${df.regime_changed ? "red" : "green"}">${esc(df.left_regime)} → ${esc(df.right_regime)} · 压力分 ${fmtSigned(df.stress_score_delta, 1)} · 仓位乘数 ${fmtSigned(df.position_scale_delta, 2, "x")}</span>
          </div>
          <div class="grid-2">
            <div>
              <div class="seat-slice-title">8 大核心 KPI 变动</div>
              <table class="data-table">
                <thead><tr><th>指标</th><th>基期</th><th>对比期</th><th>变动</th></tr></thead>
                <tbody>
                  ${(df.kpi_deltas || []).map((k) => `<tr><td>${esc(k.label)}</td><td class="mono">${fmtNum(k.left, 2)}</td><td class="mono">${fmtNum(k.right, 2)}</td><td class="mono">${fmtSigned(k.delta, 2)}</td></tr>`).join("")}
                </tbody>
              </table>
            </div>
            <div>
              <div class="seat-slice-title">24 顶点 GARCH-EVT ES 变动 Top</div>
              <table class="data-table">
                <thead><tr><th>标的</th><th>基期 ES</th><th>对比期 ES</th><th>Δ ES</th></tr></thead>
                <tbody>
                  ${(df.vertex_es_deltas || []).slice(0, 8).map((v) => `<tr><td class="mono"><strong>${esc(v.symbol)}</strong></td><td class="mono">${fmtNum(v.left_es_pct, 2, "%")}</td><td class="mono">${fmtNum(v.right_es_pct, 2, "%")}</td><td class="mono" style="color:${v.es_delta_pct > 0 ? "#dc2626" : "#059669"}">${fmtSigned(v.es_delta_pct, 2, "%")}</td></tr>`).join("")}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      `;
    } catch (err) {
      box.innerHTML = `<div class="badge red">对比失败: ${esc(err.message)}</div>`;
    }
  }

  /* ==================== Tab 6: 全栈十席风险数据模型 (Shared vs Seat-Specific) ==================== */
  function renderSeatsTab() {
    if (!rState.seatsData) {
      loadSeatsData();
      return;
    }
    const sd = rState.seatsData;
    const order = sd.seat_order || [];
    const seats = sd.seats || {};

    // 共享底座说明
    const sharedBox = $("seats-shared-core-pills");
    if (sharedBox) {
      sharedBox.innerHTML = (sd.shared_core_fields || []).map((f) => `
        <div class="seat-slice-card">
          <div class="seat-slice-title">${esc(f.label)}</div>
          <div class="card-sub">${esc(f.purpose)}</div>
        </div>
      `).join("");
    }

    // 10 席选择器
    const selList = $("seats-selector-list");
    if (selList) {
      selList.innerHTML = order.map((sid) => {
        const p = seats[sid];
        if (!p) return "";
        const ac = (p.alerts || []).length;
        return `
          <button type="button" class="seat-pick-btn ${rState.selectedSeat === sid ? "active" : ""}" data-seat="${esc(sid)}">
            <div class="seat-pick-top">
              <span class="mono">${esc(sid)} <span style="font-weight:400;color:var(--text-muted);">(${esc(p.seat.node)} :${p.seat.port})</span></span>
              <span class="badge ${ac > 0 ? "amber" : "green"}" style="font-size:10px;">${ac > 0 ? `${ac} 预警` : esc(p.seat.defense_line)}</span>
            </div>
            <div class="seat-pick-sub">${esc(p.seat.name_cn)}</div>
          </button>
        `;
      }).join("");
      selList.querySelectorAll("[data-seat]").forEach((btn) => {
        btn.addEventListener("click", () => {
          rState.selectedSeat = btn.dataset.seat;
          renderSeatsTab();
        });
      });
    }

    // 选中席位详情
    const detailBox = $("seats-detail-box");
    const proj = seats[rState.selectedSeat] || seats[order[0]];
    if (detailBox && proj) {
      const s = proj.seat;
      const sc = proj.shared_core || {};
      const alertsHtml = (proj.alerts || []).length
        ? `<div class="danger-banner" style="margin:0;">${proj.alerts.map((a) => `<div>⚠ ${esc(a)}</div>`).join("")}</div>`
        : `<div class="badge green">✓ 当前席位未触发专项风控红线告警</div>`;
      const sliceEntries = Object.entries(proj.seat_slice || {}).map(([k, val]) => `
        <div class="seat-slice-card">
          <div class="seat-slice-title mono">${esc(k)}</div>
          <pre class="mono" style="margin:0;font-size:11px;max-height:190px;overflow:auto;white-space:pre-wrap;">${esc(JSON.stringify(val, null, 2))}</pre>
        </div>
      `).join("");

      detailBox.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap;">
          <div>
            <h3 style="margin:0;font-size:15px;">${esc(s.name_cn)} <span class="badge blue mono">${esc(s.node)} :${s.port}</span> <span class="badge mono">${esc(s.defense_line)}</span></h3>
            <div class="card-sub" style="margin-top:4px;">${esc(s.mission)}</div>
          </div>
          <button type="button" class="btn btn-sm" id="btn-copy-seat-api" data-ep="${esc(proj.api_endpoint)}">复制席位 API (${esc(proj.api_endpoint)})</button>
        </div>
        ${alertsHtml}
        <div class="grid-2">
          <div class="seat-slice-card">
            <div class="seat-slice-title">全员共享公共基底（Shared Core · 同源防漂移）</div>
            <div class="mono" style="font-size:12px;line-height:1.6;">
              Snapshot: <strong>#${esc(sc.snapshot_hash || "--")}</strong> · Trust: ${esc(sc.data_trust_status)}<br/>
              Regime: <strong>${esc(sc.regime)}</strong> (${fmtNum(sc.composite_stress_score, 1)}/100, 5d ${fmtSigned(sc.stress_slope_5d, 1)})<br/>
              全局仓位乘数: <strong>${fmtNum(sc.global_position_scale, 2, "x")}</strong> · 停机建议: ${sc.trading_halt_recommended ? "YES" : "NO"}
            </div>
          </div>
          <div class="seat-slice-card">
            <div class="seat-slice-title">本席专属收集维度 & 决策产出</div>
            <div style="display:flex;flex-wrap:wrap;gap:5px;margin-bottom:6px;">
              ${(s.exclusive_domains || []).map((d) => `<span class="badge blue">${esc(d)}</span>`).join("")}
            </div>
            <div class="card-sub">输出：${(s.action_outputs || []).map((o) => esc(o)).join(" · ")}</div>
          </div>
        </div>
        <div class="seat-slice-grid">${sliceEntries}</div>
      `;
      const copyBtn = $("btn-copy-seat-api");
      if (copyBtn) {
        copyBtn.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(`${window.location.origin}${copyBtn.dataset.ep}`);
            copyBtn.textContent = "已复制 API URL ✓";
            setTimeout(() => { copyBtn.textContent = `复制席位 API (${copyBtn.dataset.ep})`; }, 1600);
          } catch {
            copyBtn.textContent = copyBtn.dataset.ep;
          }
        });
      }
    }

    // 风险维度 × 10 席共享/差异化覆盖对照矩阵表
    const covHead = $("seats-coverage-thead");
    const covBody = $("seats-coverage-tbody");
    if (covHead && covBody) {
      covHead.innerHTML = `<tr><th>风险数据模型维度</th><th>类型</th>${order.map((sid) => `<th class="mono" style="cursor:pointer;" data-pick-seat="${esc(sid)}">${esc(sid)}</th>`).join("")}</tr>`;
      covBody.innerHTML = (sd.coverage_matrix || []).map((row) => {
        const set = new Set(row.seats || []);
        const isAll = row.mode === "SHARED_ALL";
        return `
          <tr>
            <td><strong>${esc(row.domain)}</strong></td>
            <td><span class="badge ${isAll ? "green" : "blue"}">${isAll ? "全员共享" : "差异化专采"}</span></td>
            ${order.map((sid) => {
              const has = set.has(sid);
              return `<td style="text-align:center;" class="${has ? (isAll ? "cov-dot-shared" : "cov-dot-spec") : "cov-dot-none"}">${has ? (isAll ? "●" : "◆") : "·"}</td>`;
            }).join("")}
          </tr>
        `;
      }).join("");
      covHead.querySelectorAll("[data-pick-seat]").forEach((th) => {
        th.addEventListener("click", () => {
          rState.selectedSeat = th.dataset.pickSeat;
          renderSeatsTab();
        });
      });
    }
  }

  /* ==================== Tab 7: CISA 合规 · 数据血缘与模型治理 ==================== */
  function renderSecurityTab() {
    const gov = rState.terminal?.model?.governance || {};
    const sec = gov.security || {};
    const lineage = gov.lineage || [];
    const events = gov.recent_audit_events || [];

    const checkBox = $("sec-checks-grid");
    if (checkBox) {
      const checks = [
        { k: "容器非 root 运行", ok: sec.non_root_compliant, v: `UID ${sec.runtime_uid ?? "--"}` },
        { k: "只读配置挂载", ok: sec.config_readonly_verified, v: sec.config_readonly_verified ? "VERIFIED_RO" : "CHECK" },
        { k: "Quant 服务 Token 守卫", ok: sec.quant_service_token_enabled, v: sec.quant_service_token_enabled ? "ENABLED" : "UNSET" },
        { k: "写操作 Bearer 守卫", ok: sec.write_token_enabled, v: sec.write_token_enabled ? "ENABLED" : "UNSET" },
        { k: "FRED 宏观源密钥", ok: sec.fred_key_configured, v: sec.fred_key_configured ? "CONFIGURED" : "KEYLESS" },
        { k: "SEC EDGAR User-Agent", ok: sec.sec_user_agent_configured, v: sec.sec_user_agent_configured ? "CONFIGURED" : "UNSET" },
      ];
      checkBox.innerHTML = checks.map((c) => `
        <div class="seat-slice-card">
          <div class="seat-slice-title">${esc(c.k)}</div>
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span class="mono" style="font-size:12px;">${esc(c.v)}</span>
            <span class="badge ${c.ok ? "green" : "amber"}">${c.ok ? "PASS" : "WARN"}</span>
          </div>
        </div>
      `).join("");
    }

    const linBody = $("sec-lineage-tbody");
    if (linBody) {
      linBody.innerHTML = lineage.length ? lineage.map((l) => `
        <tr>
          <td><strong>${esc(l.source_name)}</strong></td>
          <td class="mono">${esc(l.category)}</td>
          <td><span class="badge ${String(l.status || "").toUpperCase() === "OK" ? "green" : "amber"}">${esc(l.status)}</span></td>
          <td class="mono">${l.series_count ?? "--"}</td>
          <td class="mono">${esc(l.latest_date || "--")}</td>
          <td class="mono">${fmtNum(l.latency_ms, 0, " ms")}</td>
          <td>${esc(l.detail || "")}</td>
        </tr>
      `).join("") : `<tr><td colspan="7" class="card-sub">暂无数据血缘记录</td></tr>`;
    }

    const audBody = $("sec-audit-tbody");
    if (audBody) {
      audBody.innerHTML = events.length ? events.slice(-30).reverse().map((e) => `
        <tr>
          <td class="mono">${esc(e.ts || "")}</td>
          <td><span class="badge ${e.severity === "ERROR" ? "red" : (e.severity === "WARNING" ? "amber" : "green")}">${esc(e.severity || "INFO")}</span></td>
          <td class="mono">${esc(e.category || "")}</td>
          <td class="mono">${esc(e.event || "")}</td>
          <td>${esc(e.message || "")}</td>
        </tr>
      `).join("") : `<tr><td colspan="5" class="card-sub">暂无安全审计事件流</td></tr>`;
    }
  }

  /* ---- 通用等比折线 SVG 渲染器（带悬停十字准星与多序列 Tooltip） ---- */
  function renderSimpleLineSvg(svgId, labels, series, opts = {}) {
    const svg = $(svgId);
    if (!svg) return;
    const W = 900, H = 220, padL = 46, padR = 16, padT = 18, padB = 28;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const n = labels.length;
    const validNums = [];
    series.forEach((s) => (s.values || []).forEach((v) => { if (v !== null && v !== undefined && !Number.isNaN(Number(v))) validNums.push(Number(v)); }));
    if (!n || !validNums.length) {
      svg.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" fill="#94a3b8" font-size="12.5">暂无序列数据</text>`;
      return;
    }
    let minV = Math.min(...validNums);
    let maxV = Math.max(...validNums);
    if (minV === maxV) { minV -= 1; maxV += 1; }
    const padV = (maxV - minV) * 0.1;
    minV -= padV;
    maxV += padV;

    const xFor = (i) => (n === 1 ? padL + plotW / 2 : padL + (i / (n - 1)) * plotW);
    const yFor = (v) => padT + plotH * (1 - (Number(v) - minV) / (maxV - minV));

    let html = "";
    for (let k = 0; k <= 4; k++) {
      const tv = minV + ((maxV - minV) * k) / 4;
      const y = yFor(tv).toFixed(1);
      html += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="${opts.dark ? "#1e293b" : "#e2e8f0"}" stroke-width="1"/>`;
      html += `<text x="${padL - 6}" y="${Number(y) + 3}" text-anchor="end" fill="#94a3b8" font-size="10" font-family="ui-monospace,monospace">${tv.toFixed(1)}${esc(opts.yUnit || "")}</text>`;
    }

    series.forEach((s) => {
      const pts = [];
      (s.values || []).forEach((v, i) => {
        if (i < n && v !== null && v !== undefined && !Number.isNaN(Number(v))) {
          pts.push(`${xFor(i).toFixed(1)},${yFor(v).toFixed(1)}`);
        }
      });
      if (pts.length) {
        html += `<polyline points="${pts.join(" ")}" fill="none" stroke="${s.color}" stroke-width="2" ${s.dashed ? 'stroke-dasharray="5 4"' : ""} stroke-linejoin="round"/>`;
      }
    });

    const idxs = n >= 4 ? [0, Math.floor(n / 3), Math.floor((2 * n) / 3), n - 1] : [0, n - 1];
    idxs.forEach((idx, k) => {
      const anchor = k === 0 ? "start" : (k === idxs.length - 1 ? "end" : "middle");
      html += `<text x="${xFor(idx).toFixed(1)}" y="${H - 6}" text-anchor="${anchor}" font-size="10" fill="#94a3b8" font-family="ui-monospace,monospace">${esc(labels[idx])}</text>`;
    });

    html += `<line class="sl-vline" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#fbbf24" stroke-dasharray="3 3" stroke-width="1" visibility="hidden"/>`;
    html += `<rect class="sl-overlay" x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="transparent" style="cursor:crosshair;"/>`;
    svg.innerHTML = html;

    const ov = svg.querySelector(".sl-overlay");
    const vl = svg.querySelector(".sl-vline");
    if (ov && vl) {
      ov.addEventListener("mousemove", (ev) => {
        const rect = svg.getBoundingClientRect();
        const svgX = ((ev.clientX - rect.left) / rect.width) * W;
        const idx = Math.round(Math.max(0, Math.min(1, (svgX - padL) / plotW)) * (n - 1));
        const px = xFor(idx).toFixed(1);
        vl.setAttribute("x1", px);
        vl.setAttribute("x2", px);
        vl.setAttribute("visibility", "visible");
        const lines = series.map((s) => `<span style="color:${s.color};">■</span> ${esc(s.name)}：<strong>${fmtNum((s.values || [])[idx], 2, opts.yUnit || "")}</strong>`);
        showTooltip(ev, `<strong>${esc(labels[idx])}</strong><br/>${lines.join("<br/>")}`);
      });
      ov.addEventListener("mouseleave", () => {
        vl.setAttribute("visibility", "hidden");
        hideTooltip();
      });
    }
  }

  /* ---- 绑定全部风险控制面交互事件 ---- */
  function bindRiskEvents() {
    if (rState.initialized) return;
    rState.initialized = true;

    document.querySelectorAll("#frm-tablist .frm-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchRiskTab(btn.dataset.rtab));
    });

    const trustBtn = $("btn-frm-trust");
    if (trustBtn) trustBtn.addEventListener("click", () => switchRiskTab("SECURITY"));

    const modelsBtn = $("btn-frm-sr26-models");
    if (modelsBtn) modelsBtn.addEventListener("click", openSr26ModelsDialog);
    const secModelsBtn = $("btn-sec-open-sr26");
    if (secModelsBtn) secModelsBtn.addEventListener("click", openSr26ModelsDialog);

    const replaySel = $("risk-replay-select");
    if (replaySel) {
      replaySel.addEventListener("change", () => {
        rState.replaySnapshotId = replaySel.value ? Number(replaySel.value) : null;
        loadTerminal(false);
        loadSeatsData();
      });
    }

    const btnRef = $("btn-l0-refresh");
    if (btnRef) {
      btnRef.addEventListener("click", () => {
        loadTerminal(true);
        loadSeatsData();
        if (rState.activeTab === "HISTORY") renderHistoryTab();
      });
    }

    const btnUpstream = $("btn-frm-upstream-sync");
    if (btnUpstream) {
      btnUpstream.addEventListener("click", async () => {
        btnUpstream.disabled = true;
        const prev = btnUpstream.textContent;
        btnUpstream.textContent = "上游同步中...";
        try {
          const res = await host().apiFetch("/api/jobs/frm_upstream_sync", { method: "POST" });
          await loadTerminal(true);
          if (res.archive_job && host().followJob) host().followJob(res.archive_job);
        } catch (err) {
          const warnEl = $("frm-warnings-bar");
          if (warnEl) {
            warnEl.textContent = `上游同步提示：${err.message}`;
            warnEl.classList.remove("hidden");
          }
        } finally {
          btnUpstream.disabled = false;
          btnUpstream.textContent = prev;
        }
      });
    }

    const tailBucket = $("tail-bucket-filter");
    if (tailBucket) {
      tailBucket.addEventListener("change", () => {
        rState.bucketFilter = tailBucket.value;
        renderHeroAndBuckets();
        renderTailTab();
      });
    }
    const tailSort = $("tail-sort-select");
    if (tailSort) {
      tailSort.addEventListener("change", () => {
        rState.vertexSort = tailSort.value;
        renderTailTab();
      });
    }

    const btnCreditLookup = $("btn-credit-lookup");
    if (btnCreditLookup) btnCreditLookup.addEventListener("click", lookupSingleNameCredit);
    const creditInput = $("credit-lookup-symbol");
    if (creditInput) {
      creditInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); lookupSingleNameCredit(); }
      });
    }

    const btnSandbox = $("btn-sandbox-run");
    if (btnSandbox) btnSandbox.addEventListener("click", runPortfolioSandbox);

    // Tab 5 历史记录筛选与翻页
    document.querySelectorAll("#l0-range-group .l0-range-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#l0-range-group .l0-range-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        rState.history.days = Number(btn.dataset.days || 180);
        rState.history.startDate = "";
        rState.history.endDate = "";
        if ($("l0-filter-start")) $("l0-filter-start").value = "";
        if ($("l0-filter-end")) $("l0-filter-end").value = "";
        loadHistoryData(0);
      });
    });

    const btnApply = $("btn-l0-apply-filter");
    if (btnApply) {
      btnApply.addEventListener("click", () => {
        const s = $("l0-filter-start")?.value || "";
        const e = $("l0-filter-end")?.value || "";
        if (s && e && s > e) {
          const warnEl = $("frm-warnings-bar");
          if (warnEl) {
            warnEl.textContent = "筛选日期无效：起始日期不能晚于结束日期。";
            warnEl.classList.remove("hidden");
          }
          return;
        }
        rState.history.regime = $("l0-filter-regime")?.value || "ALL";
        rState.history.startDate = s;
        rState.history.endDate = e;
        renderHistoryTab();
      });
    }

    const btnReset = $("btn-l0-reset-filter");
    if (btnReset) {
      btnReset.addEventListener("click", () => {
        rState.history.days = 180;
        rState.history.regime = "ALL";
        rState.history.startDate = "";
        rState.history.endDate = "";
        if ($("l0-filter-regime")) $("l0-filter-regime").value = "ALL";
        if ($("l0-filter-start")) $("l0-filter-start").value = "";
        if ($("l0-filter-end")) $("l0-filter-end").value = "";
        document.querySelectorAll("#l0-range-group .l0-range-btn").forEach((b) => b.classList.toggle("active", b.dataset.days === "180"));
        renderHistoryTab();
      });
    }

    const btnPrev = $("btn-l0-prev");
    if (btnPrev) btnPrev.addEventListener("click", () => loadHistoryData(Math.max(0, rState.history.offset - rState.history.limit)));
    const btnNext = $("btn-l0-next");
    if (btnNext) btnNext.addEventListener("click", () => loadHistoryData(rState.history.offset + rState.history.limit));

    // Tab 5 内 3 张历史账本切换
    const subTabs = [
      { id: "btn-l0-tab-history", panel: "l0-panel-history", key: "pit" },
      { id: "btn-l0-tab-snapshots", panel: "l0-panel-snapshots", key: "snaplog" },
      { id: "btn-l0-tab-modelsnaps", panel: "l0-panel-modelsnaps", key: "modelsnaps" },
    ];
    subTabs.forEach((st) => {
      const btn = $(st.id);
      if (!btn) return;
      btn.addEventListener("click", () => {
        rState.history.subTab = st.key;
        subTabs.forEach((x) => {
          $(x.id)?.classList.toggle("active", x.key === st.key);
          $(x.panel)?.classList.toggle("hidden", x.key !== st.key);
        });
        if (st.key === "pit") loadHistoryData(rState.history.offset);
        if (st.key === "snaplog") loadSnapLogsData();
        if (st.key === "modelsnaps") loadModelSnapshotsData();
      });
    });

    const btnDiff = $("btn-run-snapshot-diff");
    if (btnDiff) btnDiff.addEventListener("click", runSnapshotDiff);

    // 首页 L0 速览卡跳转按钮
    const btnOvRisk = $("btn-ov-jump-risk");
    if (btnOvRisk) btnOvRisk.addEventListener("click", () => host().switchView("global-risk"));
    const btnOvSeats = $("btn-ov-jump-seats");
    if (btnOvSeats) {
      btnOvSeats.addEventListener("click", () => {
        host().switchView("global-risk");
        switchRiskTab("SEATS");
      });
    }
  }

  async function loadLightweightBanner() {
    try {
      const d = await host().apiFetch("/api/l0/summary");
      const active = d.active || null;
      const km = d.quick_kpis || {};
      const reg = active?.regime || "UNINITIALIZED";
      const rc = regimeBadgeClass(reg);
      const dotCls = rc === "green" ? "green" : (rc === "amber" ? "amber" : "red");
      const pill = $("pill-l0");
      if (pill) {
        pill.className = `telemetry-pill telemetry-pill-btn mono ${rc === "green" ? "ok" : (rc === "amber" ? "warn" : "err")}`;
        pill.innerHTML = active
          ? `<span class="dot ${dotCls}"></span>L0: ${esc(reg)} ${fmtNum(active.composite_stress_score, 1)}`
          : `<span class="dot amber"></span>L0: 待同步`;
      }
      const navBadge = $("nav-l0-badge");
      if (navBadge) {
        navBadge.textContent = reg === "UNINITIALIZED" ? "FRM" : reg;
        navBadge.className = `nav-badge ${rc === "amber" || rc === "red" ? "amber" : ""}`;
      }
      const ovReg = $("ov-l0-regime");
      if (ovReg && active) {
        ovReg.textContent = `REGIME: ${reg} (${fmtNum(active.composite_stress_score, 1)}/100 | 5d ${fmtSigned(active.stress_slope_5d, 1)})`;
        ovReg.className = `frm-regime-pill ${reg}`;
      }
      if ($("ov-l0-scale") && active) $("ov-l0-scale").textContent = `${fmtNum(active.global_position_scale, 2, "x")}`;
      if ($("ov-l0-spy")) $("ov-l0-spy").textContent = fmtNum(km.spy_garch_evt_es_975_pct, 2, "%");
      if ($("ov-l0-vix")) $("ov-l0-vix").textContent = `${fmtNum(km.vix_term_ratio, 3)} (VIX ${fmtNum(km.vix_level, 2)})`;
      if ($("ov-l0-hy")) $("ov-l0-hy").textContent = fmtNum(km.hy_oas_pct, 2, "%");
      if ($("ov-l0-liq")) $("ov-l0-liq").textContent = km.fed_net_liquidity_bn != null ? `$${Number(km.fed_net_liquidity_bn).toLocaleString("en-US", { maximumFractionDigits: 1 })}B` : "--";
    } catch (err) {
      console.error("loadLightweightBanner failed:", err);
    }
  }

  window.RiskControlModule = {
    init() {
      bindRiskEvents();
    },
    async refreshBanner() {
      bindRiskEvents();
      await loadLightweightBanner();
    },
    async refresh(force = false) {
      bindRiskEvents();
      if (force) rState.sr26ModelsCache = null;
      await loadTerminal(force);
      if (rState.activeTab === "SEATS") await loadSeatsData();
      if (rState.activeTab === "HISTORY") renderHistoryTab();
    },
    openSeat(seatId) {
      bindRiskEvents();
      rState.selectedSeat = seatId;
      host().switchView("global-risk");
      switchRiskTab("SEATS");
      loadSeatsData();
    },
    switchTab: switchRiskTab,
  };
})();

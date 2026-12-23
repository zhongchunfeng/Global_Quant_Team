/* Quant Team 全栈指挥中心 V3 — 零框架依赖交互逻辑与安全 Markdown 渲染器 */
(() => {
  "use strict";

  const state = {
    currentView: "overview",
    wbTab: "split",
    activeJobId: null,
    pollTimer: null,
    lastReportMd: "",
    lastReportJson: "",
    lastTerminalText: "",
    strategies: [],
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  /* 严格防 XSS 的纯前端 Markdown 渲染器：先全量 HTML 转义再解析安全子集 */
  function renderSafeMarkdown(md) {
    if (!md || !md.trim()) {
      return '<div class="card-sub">暂无可渲染的 Markdown 内容（纯脚本输出请查看右侧深色终端）。</div>';
    }
    let text = md.replace(/\r\n/g, "\n");
    // 剥离 YAML frontmatter
    text = text.replace(/^---\n[\s\S]*?\n---\n*/, "");

    const codeBlocks = [];
    text = text.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, _lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push(`<pre><code>${escapeHtml(code.trimEnd())}</code></pre>`);
      return `@@CODEBLOCK_${idx}@@`;
    });

    const lines = text.split("\n");
    const out = [];
    let i = 0;
    const inlineFmt = (raw) => {
      let s = escapeHtml(raw);
      s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
      s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      return s;
    };

    while (i < lines.length) {
      const line = lines[i];
      const cbMatch = line.trim().match(/^@@CODEBLOCK_(\d+)@@$/);
      if (cbMatch) {
        out.push(codeBlocks[Number(cbMatch[1])]);
        i += 1;
        continue;
      }
      if (/^#{1,3}\s+/.test(line)) {
        const level = line.match(/^(#{1,3})/)[1].length;
        out.push(`<h${level}>${inlineFmt(line.replace(/^#{1,3}\s+/, ""))}</h${level}>`);
        i += 1;
        continue;
      }
      if (/^>\s?/.test(line)) {
        const bq = [];
        while (i < lines.length && /^>\s?/.test(lines[i])) {
          bq.push(inlineFmt(lines[i].replace(/^>\s?/, "")));
          i += 1;
        }
        out.push(`<blockquote>${bq.join("<br/>")}</blockquote>`);
        continue;
      }
      // Markdown 表格
      if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const parseRow = (r) => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
        const headers = parseRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
          bodyRows.push(parseRow(lines[i]));
          i += 1;
        }
        const thead = `<thead><tr>${headers.map((h) => `<th>${inlineFmt(h)}</th>`).join("")}</tr></thead>`;
        const tbody = `<tbody>${bodyRows.map((r) => `<tr>${r.map((c) => `<td>${inlineFmt(c)}</td>`).join("")}</tr>`).join("")}</tbody>`;
        out.push(`<table>${thead}${tbody}</table>`);
        continue;
      }
      if (/^\s*[-*]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          items.push(`<li>${inlineFmt(lines[i].replace(/^\s*[-*]\s+/, ""))}</li>`);
          i += 1;
        }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }
      if (line.trim() === "" || /^---+$/.test(line.trim())) {
        i += 1;
        continue;
      }
      out.push(`<p>${inlineFmt(line)}</p>`);
      i += 1;
    }
    return out.join("\n");
  }

  async function apiFetch(url, opts = {}) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    if (resp.status === 401) {
      $("login-modal").classList.remove("hidden");
      throw new Error("未认证，请先登录");
    }
    const text = await resp.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      if (typeof data.detail === "string") {
        msg = data.detail;
      } else if (Array.isArray(data.detail)) {
        msg = data.detail.map((e) => `${(e.loc || []).join(".")}: ${e.msg || JSON.stringify(e)}`).join("; ");
      } else if (data.detail && typeof data.detail === "object") {
        msg = JSON.stringify(data.detail);
      }
      throw new Error(msg);
    }
    return data;
  }

  /* ---- 视图切换（确保总览页极简不堆砌，重型工作台仅在功能页展示） ---- */
  function switchView(viewName) {
    state.currentView = viewName;
    document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
      const active = btn.dataset.view === viewName;
      btn.classList.toggle("active", active);
      if (active) {
        btn.setAttribute("aria-current", "page");
      } else {
        btn.removeAttribute("aria-current");
      }
    });
    ["overview", "global-risk", "execution", "hermes", "n8n", "infra", "pipeline", "audit"].forEach((v) => {
      const el = $(`view-${v}`);
      if (el) el.classList.toggle("hidden", v !== viewName);
    });
    // 总览、智能体矩阵与 P4 只读执行页保持清爽；其他功能页展示统一工作台（承接同步/脚本实时日志）
    const showWb = viewName !== "overview" && viewName !== "hermes" && viewName !== "execution";
    $("workbench-section").classList.toggle("hidden", !showWb);

    if (viewName === "overview") { loadOverview(); loadL0Summary(); loadExecutionSummary(); }
    if (viewName === "execution") loadExecutionSummary();
    if (viewName === "global-risk") {
      if (window.RiskControlModule) window.RiskControlModule.refresh(false);
    }
    if (viewName === "hermes") loadHermesHealth();
    if (viewName === "n8n") loadN8nStatus();
  }

  function applyWorkbenchTab(tab) {
    state.wbTab = tab;
    document.querySelectorAll(".wb-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.wbtab === tab);
    });
    const body = $("wb-body");
    const rep = $("wb-report-pane");
    const term = $("wb-terminal-pane");

    if (tab === "split") {
      body.classList.remove("single");
      rep.classList.remove("hidden");
      term.classList.remove("hidden");
      rep.innerHTML = renderSafeMarkdown(state.lastReportMd);
    } else if (tab === "report") {
      body.classList.add("single");
      rep.classList.remove("hidden");
      term.classList.add("hidden");
      rep.innerHTML = renderSafeMarkdown(state.lastReportMd);
    } else if (tab === "terminal") {
      body.classList.add("single");
      rep.classList.add("hidden");
      term.classList.remove("hidden");
    } else if (tab === "json") {
      body.classList.add("single");
      rep.classList.remove("hidden");
      term.classList.add("hidden");
      rep.innerHTML = `<pre><code>${escapeHtml(state.lastReportJson || "当前任务无独立 JSON 证据包。")}</code></pre>`;
    }
  }

  /* ---- 加载 V3 今日情报总览 ---- */
  async function loadOverview() {
    try {
      const dateVal = $("overview-date").value || "";
      const q = dateVal ? `?date=${encodeURIComponent(dateVal)}` : "";
      const data = await apiFetch(`/api/overview/daily${q}`);

      if (!$("overview-date").value && data.date_cst) {
        $("overview-date").value = data.date_cst;
      }
      $("overview-subtitle").textContent = `${data.date_cst} (CST) · 来自 macro / pm / 多智能体实时采集 · 详细运维工具已收归左侧菜单`;

      // 更新顶部链接
      if (data.n8n_public_url) {
        $("btn-top-n8n").href = data.n8n_public_url;
        $("link-n8n-public").href = data.n8n_public_url;
      }
      if (data.n8n_lan_url) $("link-n8n-lan").href = data.n8n_lan_url;

      // KPI 1: 今日宏观事件
      const macros = data.macro_events || [];
      const highCount = macros.filter((m) => m.impact === "HIGH").length;
      $("kpi-macro-count").textContent = `${macros.length} 条`;
      $("kpi-macro-foot").textContent = highCount > 0 ? `其中高危 ${highCount} 条 · 已同步禁交窗` : "今日暂无高危宏观事件";
      $("macro-count-label").textContent = `${macros.length} 项重点`;

      // KPI 2: 账户净值与心跳
      const acc = data.account || {};
      const eq = acc.equity != null ? `$${Number(acc.equity).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : "--";
      $("kpi-equity").textContent = eq;
      const hbRate = acc.hb_24h ? `${((acc.normal_24h / acc.hb_24h) * 100).toFixed(1)}%` : "--";
      const snapTs = acc.latest_ts_cst ? ` · 快照 ${acc.latest_ts_cst.slice(5, 16)}` : "";
      $("kpi-hb-foot").textContent = `HK Bridge ${acc.bridge_state || "Unknown"} · 24h ${hbRate}${snapTs}`;

      // KPI 3: 今日智能体产出
      const bb = data.blackbox || {};
      $("kpi-today-decisions").textContent = `${bb.today_rows || 0} 条记录`;
      $("kpi-pending-g4").textContent = `待 CIO 终审 ${data.pending_g4_count || 0} 项` + (data.pending_g4_top ? ` (${data.pending_g4_top})` : "");

      // KPI 4 & 顶部 A1 链徽章
      const pillChain = $("pill-chain");
      if (!data.adl_initialized) {
        $("kpi-health-text").textContent = "待初始化";
        $("kpi-health-foot").textContent = "请先在 NUC 执行 01_run_aaia_db_init.sh";
        pillChain.className = "telemetry-pill warn";
        pillChain.innerHTML = '<span class="dot amber"></span>A1链: 待建表';
      } else if ((bb.chain_breaks || 0) > 0) {
        $("kpi-health-text").textContent = "断链告警";
        $("kpi-health-text").className = "kpi-value";
        $("kpi-health-text").style.color = "var(--red)";
        $("kpi-health-foot").textContent = `检测到 ${bb.chain_breaks} 处哈希异常`;
        pillChain.className = "telemetry-pill err";
        pillChain.innerHTML = '<span class="dot red"></span>A1链: TAMPER';
      } else {
        $("kpi-health-text").textContent = "全部正常";
        $("kpi-health-text").style.color = "";
        $("kpi-health-foot").textContent = `黑匣子 ${bb.total_rows || 0} 条 · 尾链 ${bb.tail_hash || "GENESIS"}`;
        pillChain.className = "telemetry-pill ok";
        pillChain.innerHTML = `<span class="dot green"></span>A1链: VERIFIED (${bb.total_rows || 0})`;
      }

      // 渲染宏观新闻列表
      const macroBox = $("overview-macro-list");
      if (macros.length === 0) {
        macroBox.innerHTML = '<div class="card-sub">当日及未来 24 小时暂无中高危宏观禁交易事件记录（WF-02 每日 07:30 自动采集）。</div>';
      } else {
        macroBox.innerHTML = macros.map((ev) => {
          const isHigh = ev.impact === "HIGH";
          return `
            <div class="news-item">
              <div class="news-head">
                <div class="news-title">
                  <span class="badge ${isHigh ? "red" : "amber"}">${isHigh ? "HIGH 高危" : "MEDIUM 中危"}</span>
                  <span>${escapeHtml(ev.event_name)}</span>
                </div>
                <span class="news-window ${isHigh ? "" : "med"}">禁交窗 ${escapeHtml(ev.start_cst)} ~ ${escapeHtml(ev.end_cst)} CST</span>
              </div>
              <div class="news-desc">由 <span class="mono">${escapeHtml(ev.source_agent)}</span> 写入 <span class="mono">blackout_events</span>${ev.start_utc ? `（UTC: ${escapeHtml(ev.start_utc)}）` : ""}</div>
              <div class="news-tags"><span class="sym-tag">${escapeHtml(ev.symbol)}</span></div>
            </div>
          `;
        }).join("");
      }

      // 渲染 PM 日结简报
      const pm = data.pm_briefing;
      if (pm && pm.report) {
        $("overview-pm-briefing").textContent = pm.report;
        $("pm-briefing-time").textContent = `WF-04 · ${pm.ts_cst || ""}`;
        $("pm-briefing-trace").textContent = pm.trace_id || "--";
      } else {
        $("overview-pm-briefing").textContent = "暂无 WF-04 运营日结简报（周二至周六 05:30 自动生成）。";
        $("pm-briefing-trace").textContent = "--";
      }

      // 渲染智能体动态与研究情报流（优先展示黑匣子决策，其次 audit_log / research_queue）
      const feedBox = $("overview-agent-feed");
      const feedItems = [];
      (bb.recent_decisions || []).slice(0, 6).forEach((d) => {
        feedItems.push({
          time: d.ts_cst,
          actor: d.actor,
          badgeCls: d.veto_flag === true ? "red" : (d.actor === "human_cio" ? "amber" : "blue"),
          text: `[${d.workflow_id}] ${d.ref_id} · ${d.output_preview || "(无文本摘要)"}`,
          traceId: d.trace_id,
          strategyId: d.ref_id,
        });
      });
      if (feedItems.length === 0) {
        (data.audit_feed || []).slice(0, 6).forEach((a) => {
          feedItems.push({
            time: `${a.date_cst.slice(5)} ${a.ts_cst}`,
            actor: a.actor,
            badgeCls: "blue",
            text: `${a.action} ${a.strategy_id ? `(${a.strategy_id})` : ""} · ${a.summary}`,
            traceId: a.trace_id || "",
            strategyId: a.strategy_id || "",
          });
        });
      }
      if (feedItems.length === 0) {
        feedBox.innerHTML = '<div class="card-sub">暂无智能体决策或研究情报记录。</div>';
      } else {
        feedBox.innerHTML = feedItems.map((it) => `
          <div class="feed-row">
            <div class="feed-left">
              <span class="feed-time">${escapeHtml(it.time)}</span>
              <span class="badge ${it.badgeCls}">${escapeHtml(it.actor)}</span>
              <span class="feed-text" title="${escapeHtml(it.text)}">${escapeHtml(it.text)}</span>
            </div>
            <button class="link-action" data-trace="${escapeHtml(it.traceId)}" data-sid="${escapeHtml(it.strategyId)}">在智能体审计中溯源 →</button>
          </div>
        `).join("");
        feedBox.querySelectorAll(".link-action").forEach((btn) => {
          btn.addEventListener("click", () => {
            const tid = btn.dataset.trace || "";
            const sid = btn.dataset.sid || "";
            switchView("audit");
            $("exp-trace-id").value = tid;
            $("exp-strategy-id").value = tid ? "" : sid;
            triggerJob("/api/jobs/explain_decision", {
              strategy_id: tid ? "" : sid,
              trace_id: tid,
              latest: 3,
            });
          });
        });
      }
    } catch (err) {
      console.error("loadOverview failed:", err);
    }
  }

  /* ---- 加载 Hermes 10 席探活与顶部节点状态 ---- */
  async function loadHermesHealth() {
    try {
      const data = await apiFetch("/api/hermes/health");
      const s = data.summary;
      $("hermes-summary-badge").textContent = `${s.online} / ${s.total} 在线`;
      $("hermes-summary-badge").className = s.online === s.total ? "badge green" : "badge amber";

      // 更新顶部单行遥测胶囊
      const pMac = $("pill-mac");
      pMac.className = s.mac_online > 0 ? "telemetry-pill ok" : "telemetry-pill warn";
      pMac.innerHTML = `<span class="dot ${s.mac_online > 0 ? "green" : "amber"}"></span>Mac: ${s.mac_online}/${s.mac_total}`;

      const pNuc = $("pill-nuc");
      pNuc.className = s.nuc_online === s.nuc_total ? "telemetry-pill ok" : "telemetry-pill warn";
      pNuc.innerHTML = `<span class="dot ${s.nuc_online === s.nuc_total ? "green" : "amber"}"></span>NUC: ${s.nuc_online}/${s.nuc_total}`;

      const hk = data.infra.hk_bridge;
      const pHk = $("pill-hk");
      pHk.className = hk.online ? "telemetry-pill ok mono" : "telemetry-pill err mono";
      pHk.innerHTML = `<span class="dot ${hk.online ? "green" : "red"}"></span>HK MT5: ${hk.online ? `${hk.latency_ms}ms` : "离线"}`;

      const seatRiskTag = {
        validator: "正态缺口 / SR 26-2 回测",
        risk: "全视角 GARCH-EVT / 信用雷达",
        pm: "6桶预算 / 分散度红利",
        compliance: "SR 26-2 台账 / CISA 血缘",
        "cio-advisor": "危机重演 / 反事实冲击",
        macro: "G4 流动性 / 期权左尾",
        sre: "血缘延迟 / 故障域隔离",
        researcher: "PIT 体制 / Rama Cont",
        constructor: "Ledoit-Wolf / t-Copula",
        quantdev: "symbol_overrides / FRTB LH",
      };
      const renderTile = (a) => `
        <div class="agent-tile ${a.online ? "" : "offline"}">
          <div class="agent-tile-head">
            <span class="agent-name"><span class="dot ${a.online ? "green" : "amber"}"></span>${escapeHtml(a.name)}</span>
            <span class="agent-lat ${a.online ? "" : "offline"}">${a.online ? `${a.latency_ms}ms` : "离线/休眠"}</span>
          </div>
          <div class="agent-meta">${escapeHtml(a.role_cn)} · <span class="mono">:${a.port}</span></div>
          <div class="agent-model">${escapeHtml(a.model_id)}</div>
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-top:6px;padding-top:6px;border-top:1px dashed var(--border);">
            <span style="font-size:10.5px;color:var(--text-muted);">${escapeHtml(seatRiskTag[a.name] || "L0 共享基底")}</span>
            <button type="button" class="link-action btn-open-seat-risk" data-seat="${escapeHtml(a.name)}" style="font-size:11px;">风控模型 →</button>
          </div>
        </div>
      `;

      $("hermes-nuc-grid").innerHTML = data.agents.filter((a) => a.node === "NUC").map(renderTile).join("");
      $("hermes-mac-grid").innerHTML = data.agents.filter((a) => a.node === "MAC").map(renderTile).join("");
      document.querySelectorAll(".btn-open-seat-risk").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (window.RiskControlModule) window.RiskControlModule.openSeat(btn.dataset.seat);
        });
      });

      // 同步更新 Mac 3 席模型切换桥状态与副标题
      if (data.mac_llm) {
        const ml = data.mac_llm;
        const b = $("mac-llm-bridge-badge");
        if (b) {
          b.textContent = ml.admin_online ? "受控切换桥 :8650 在线" : "离线降级 (生成本机命令)";
          b.className = ml.admin_online ? "badge green" : "badge amber";
        }
        const rolesObj = ml.roles || {};
        const rModel = rolesObj.researcher ? `${rolesObj.researcher.model} (${rolesObj.researcher.reasoning_effort})` : "gemini-4-neon (high)";
        const sub = $("mac-llm-subtitle");
        if (sub) sub.textContent = `现行模型：${rModel} · 支持按席位动态切换`;
      }

      const infraItems = [
        { title: "NUC Bridge Relay (:8701)", d: data.infra.relay, desc: "HMAC 跨境签名中继（零 LLM）" },
        { title: "NUC OOS Backtest (:8702)", d: data.infra.backtest, desc: "AST 静态审计 + 确定性回测沙盒" },
        { title: "HK MT5 Bridge (:8700)", d: data.infra.hk_bridge, desc: "香港节点 VTMarkets-Demo 只读桥" },
      ];
      if (data.infra.frm_bridge) {
        infraItems.push({ title: "Global FRM V2 (:8703)", d: data.infra.frm_bridge, desc: "L0 全球系统性风险确定性算核" });
      }
      $("infra-services-grid").innerHTML = infraItems.map((x) => `
        <div class="agent-tile ${x.d.online ? "" : "offline"}">
          <div class="agent-tile-head">
            <span class="agent-name"><span class="dot ${x.d.online ? "green" : "red"}"></span>${escapeHtml(x.title)}</span>
            <span class="agent-lat ${x.d.online ? "" : "offline"}">${x.d.online ? `${x.d.latency_ms}ms` : "异常"}</span>
          </div>
          <div class="agent-meta">${escapeHtml(x.desc)} · ${escapeHtml(x.d.detail || "")}</div>
        </div>
      `).join("");
    } catch (err) {
      console.error("loadHermesHealth failed:", err);
    }
  }

  /* ---- 加载 n8n 拓扑遥测与策略下拉框 ---- */
  async function loadN8nStatus() {
    try {
      const d = await apiFetch("/api/n8n/status");
      $("svg-wf01-meta").textContent = `market_bars · ${d.wf01_total_bars || 0} 根`;
      $("svg-wf02-meta").textContent = `生效事件 ${d.wf02_active_events || 0} · ${d.wf02_last_sync || "--"}`;
      $("svg-wf07-meta").textContent = `${d.wf07_state || "Unknown"} · ${d.wf07_last_hb || "--"}`;
      if ($("svg-wf10-meta")) {
        $("svg-wf10-meta").textContent = `${d.wf10_regime || "N/A"} · ${d.wf10_last_sync || "--"}`;
      }
      if ($("svg-wf11-meta")) {
        $("svg-wf11-meta").textContent = `活跃池 ${d.wf11_active_symbols ?? "--"} · ${d.wf11_last_review || "--"}`;
      }
      $("svg-wf04-meta").textContent = `最近生成: ${d.wf04_last_report || "--"}`;
      $("svg-wf09-meta").textContent = `q:${d.wf09_queued || 0} run:${d.wf09_running || 0} ok:${d.wf09_done || 0}`;
      $("svg-wf05-meta").textContent = `策略总数: ${d.wf05_strategies_count || 0}`;
      $("svg-wf06-meta").textContent = `最近评审: ${d.wf06_last_ic || "--"}`;

      state.strategies = d.strategies || [];
      const opts = state.strategies.length
        ? state.strategies.map((s) => `<option value="${escapeHtml(s.strategy_id)}">${escapeHtml(s.strategy_id)} (${escapeHtml(s.stage)})</option>`).join("")
        : '<option value="">暂无已登记策略</option>';
      $("wf06-strategy-select").innerHTML = opts;
      $("so-strategy-id").innerHTML = opts;

      if (d.symbols && d.symbols.length) {
        $("backfill-symbol").innerHTML = '<option value="">全部已注册品种</option>' +
          d.symbols.map((sym) => `<option value="${escapeHtml(sym)}">${escapeHtml(sym)}</option>`).join("");
      }
    } catch (err) {
      console.error("loadN8nStatus failed:", err);
    }
  }

  /* ---- 加载左侧历史归档 ---- */
  async function loadArchives() {
    try {
      const data = await apiFetch("/api/reports");
      const box = $("sidebar-archives");
      const list = data.reports || [];
      if (list.length === 0) {
        box.innerHTML = '<div class="card-sub" style="padding:6px 10px;">暂无已生成底稿或日志</div>';
        return;
      }
      box.innerHTML = list.slice(0, 8).map((r) => `
        <button class="archive-item" data-kind="${escapeHtml(r.kind)}" data-file="${escapeHtml(r.filename)}">
          <div class="archive-name truncate" title="${escapeHtml(r.filename)}">${escapeHtml(r.filename)}</div>
          <div class="archive-meta">
            <span class="badge ${r.kind === "audit" ? "green" : (r.kind === "dossier" ? "blue" : "")}">${escapeHtml(r.label)}</span>
            <span class="mono">${escapeHtml(r.mtime_cst)}</span>
          </div>
        </button>
      `).join("");

      box.querySelectorAll(".archive-item").forEach((btn) => {
        btn.addEventListener("click", () => openArchivedReport(btn.dataset.kind, btn.dataset.file));
      });
    } catch (err) {
      console.error("loadArchives failed:", err);
    }
  }

  async function openArchivedReport(kind, filename) {
    try {
      const r = await apiFetch(`/api/reports/${encodeURIComponent(kind)}/${encodeURIComponent(filename)}`);
      switchView("audit");
      $("wb-cmd").textContent = `归档查看: ${r.filename}`;
      $("wb-status-badge").textContent = "历史归档";
      $("wb-status-badge").className = "badge blue";
      const fname = String(r.filename || filename || "");
      if (fname.endsWith(".md")) {
        state.lastReportMd = r.content || "";
        state.lastReportJson = r.json_content || "";
        state.lastTerminalText = `归档文件: ${fname}\n大小: ${(r.content || "").length} 字符`;
        $("wb-terminal-pane").textContent = state.lastTerminalText;
        applyWorkbenchTab("report");
      } else if (fname.endsWith(".json")) {
        state.lastReportMd = "";
        state.lastReportJson = r.content || "";
        state.lastTerminalText = `JSON 证据包: ${fname}\n大小: ${(r.content || "").length} 字符`;
        $("wb-terminal-pane").textContent = state.lastTerminalText;
        applyWorkbenchTab("json");
      } else {
        state.lastReportMd = "";
        state.lastTerminalText = r.content || "";
        state.lastReportJson = "";
        $("wb-terminal-pane").textContent = state.lastTerminalText;
        applyWorkbenchTab("terminal");
      }
      updateDownloadLinks(kind, r.filename, kind, r.json_filename);
    } catch (err) {
      alert("打开归档失败: " + err.message);
    }
  }

  function updateDownloadLinks(mdKind, mdFile, jsonKind, jsonFile) {
    const dlMd = $("btn-dl-md");
    const dlJson = $("btn-dl-json");
    if (mdFile && mdKind) {
      dlMd.href = `/api/reports/${encodeURIComponent(mdKind)}/${encodeURIComponent(mdFile)}/download`;
      dlMd.classList.remove("hidden");
    } else {
      dlMd.classList.add("hidden");
    }
    if (jsonFile && jsonKind) {
      dlJson.href = `/api/reports/${encodeURIComponent(jsonKind)}/${encodeURIComponent(jsonFile)}/download`;
      dlJson.classList.remove("hidden");
    } else {
      dlJson.classList.add("hidden");
    }
  }

  /* ---- 通用异步脚本作业触发 + 实时轮询终端流 ---- */
  async function triggerJob(endpoint, payload = {}) {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    $("workbench-section").classList.remove("hidden");
    $("wb-status-badge").textContent = "提交中...";
    $("wb-status-badge").className = "badge amber";
    $("wb-terminal-pane").textContent = "正在启动受控白名单子进程...";
    state.lastReportMd = "";
    state.lastReportJson = "";
    updateDownloadLinks("", "", "", "");

    try {
      const summary = await apiFetch(endpoint, { method: "POST", body: JSON.stringify(payload) });
      state.activeJobId = summary.job_id;
      $("wb-cmd").textContent = summary.cmd_display;
      $("wb-status-badge").textContent = "运行中...";
      $("wb-status-badge").className = "badge amber";
      applyWorkbenchTab("split");

      const pollOnce = async () => {
        if (!state.activeJobId) return;
        const job = await apiFetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}`);
        state.lastTerminalText = job.output || "";
        const term = $("wb-terminal-pane");
        term.textContent = state.lastTerminalText;
        term.scrollTop = term.scrollHeight;

        if (job.status !== "running") {
          clearInterval(state.pollTimer);
          state.pollTimer = null;
          const sec = job.duration_ms != null ? `${(job.duration_ms / 1000).toFixed(2)}s` : "--";
          const ok = job.status === "succeeded";
          $("wb-status-badge").textContent = `${ok ? "执行完成" : "执行失败"} · Exit ${job.exit_code} · ${sec}`;
          $("wb-status-badge").className = ok ? (job.exit_code === 0 ? "badge green" : "badge amber") : "badge red";

          if (job.md_content) {
            state.lastReportMd = job.md_content;
            state.lastReportJson = job.json_content || "";
            applyWorkbenchTab("split");
          } else {
            state.lastReportMd = `### ${job.title}\n\n- 状态：**${job.status}** (Exit \`${job.exit_code}\`)\n- 耗时：\`${sec}\`\n- 完整输出请见右侧终端（或归档日志 \`${job.log_filename}\`）。`;
            applyWorkbenchTab("split");
          }
          updateDownloadLinks(job.md_kind, job.md_filename, job.json_kind, job.json_filename);
          if ((job.action === "hk_diagnose" || job.action === "hk_heal") && job.json_content) {
            renderHkDiagResult(job.json_content);
            loadHermesHealth();
            if (job.action === "hk_heal") loadOverview();
          }
          if (String(job.action || "").startsWith("frm_l0_sync_")) {
            if (window.RiskControlModule) window.RiskControlModule.refresh(true);
            else loadL0Summary();
          }
          loadArchives();
        }
      };

      await pollOnce();
      state.pollTimer = setInterval(pollOnce, 1000);
    } catch (err) {
      $("wb-status-badge").textContent = "启动失败";
      $("wb-status-badge").className = "badge red";
      $("wb-terminal-pane").textContent = `[ERROR] ${err.message}`;
    }
  }

  /* ---- 渲染 HK MT5 4 跳诊断结果到基建卡片 ---- */
  function renderHkDiagResult(jsonText) {
    try {
      const data = typeof jsonText === "string" ? JSON.parse(jsonText) : jsonText;
      const finalObj = data.after || data.before || {};
      const hops = Array.isArray(finalObj.hops) ? finalObj.hops : [];
      const rootCause = data.final_root_cause || finalObj.root_cause || "UNKNOWN";
      const ok = Boolean(data.final_ok ?? finalObj.ok);

      const badge = $("hk-diag-root-badge");
      if (badge) {
        badge.textContent = ok ? "OK · 全链路健康" : `异常 · ${rootCause}`;
        badge.className = ok ? "badge green mono" : "badge red mono";
      }

      const container = $("hk-diag-hops");
      if (container && hops.length > 0) {
        container.innerHTML = hops.map((h) => `
          <div class="agent-tile ${h.ok ? "" : "offline"}">
            <div class="agent-tile-head">
              <span class="agent-name"><span class="dot ${h.ok ? "green" : "red"}"></span>${escapeHtml(h.hop)}</span>
              <span class="agent-lat ${h.ok ? "" : "offline"}">${h.ok ? `${h.elapsed_ms}ms` : `HTTP ${h.status_code}`}</span>
            </div>
            <div class="agent-meta">${escapeHtml(h.detail || "")}</div>
          </div>
        `).join("");
      }
    } catch (err) {
      console.error("renderHkDiagResult failed:", err);
    }
  }

  /* ---- 绑定全部按钮与表单事件 ---- */
  function bindEvents() {
    // 左侧导航
    document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    // 首页快捷入口跳转
    document.querySelectorAll("[data-jump]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.jump));
    });
    // 工作台视图切换
    document.querySelectorAll(".wb-tab").forEach((btn) => {
      btn.addEventListener("click", () => applyWorkbenchTab(btn.dataset.wbtab));
    });

    $("btn-global-refresh").addEventListener("click", () => {
      loadHermesHealth();
      loadOverview();
      loadL0Summary();
      loadExecutionSummary();
      loadN8nStatus();
      loadArchives();
    });
    $("btn-refresh-overview").addEventListener("click", () => {
      loadOverview();
      loadExecutionSummary();
    });
    const btnRefreshExec = $("btn-refresh-execution");
    if (btnRefreshExec) btnRefreshExec.addEventListener("click", loadExecutionSummary);
    $("overview-date").addEventListener("change", loadOverview);
    $("btn-probe-hermes").addEventListener("click", loadHermesHealth);
    $("btn-refresh-n8n").addEventListener("click", loadN8nStatus);

    // P0-P1 按钮
    $("btn-run-smoke").addEventListener("click", () => {
      triggerJob("/api/jobs/smoke_tool_calling", {
        target: $("smoke-target").value,
        rounds: Number($("smoke-rounds").value || 5),
      });
    });
    $("btn-run-heartbeat").addEventListener("click", () => {
      triggerJob("/api/jobs/hk_heartbeat", {});
    });
    $("btn-run-hk-diagnose").addEventListener("click", () => {
      triggerJob("/api/jobs/hk_diagnose", {
        symbols: ($("hk-diag-symbols").value || "").trim(),
      });
    });
    $("btn-run-hk-heal").addEventListener("click", () => {
      const syms = ($("hk-diag-symbols").value || "").trim();
      const symsDisplay = syms || "自动读取 symbol_registry 活跃池";
      const force = Boolean($("hk-heal-force").checked);
      if (!confirm(`确认向 HK 执行桥发起受控 MT5 IPC 重连并复检吗？\n校验品种：${symsDisplay}\n（仅重连 MT5 IPC，绝不触碰 Frozen 锁仓保护，本次操作将写入审计日志）`)) {
        return;
      }
      triggerJob("/api/jobs/hk_heal", {
        symbols: syms,
        force,
        reason: "web_console_manual_heal",
      });
    });
    $("btn-copy-hk-fallback").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText($("hk-fallback-cmd").textContent || "");
        const btn = $("btn-copy-hk-fallback");
        const prev = btn.textContent;
        btn.textContent = "已复制";
        setTimeout(() => { btn.textContent = prev; }, 1500);
      } catch (err) {
        alert("复制失败，请手动选中命令复制");
      }
    });

    // P3 按钮
    $("btn-run-backfill").addEventListener("click", () => {
      triggerJob("/api/jobs/backfill_bars", {
        symbol: $("backfill-symbol").value,
        count: Number($("backfill-count").value || 500),
      });
    });
    $("btn-run-canary").addEventListener("click", () => {
      triggerJob("/api/jobs/canary_traps", {});
    });
    $("btn-run-baseline").addEventListener("click", () => {
      triggerJob("/api/jobs/baseline_g0_g4", {});
    });

    // n8n 快捷触发
    $("btn-run-wf06").addEventListener("click", () => {
      const sid = $("wf06-strategy-select").value;
      if (!sid) { alert("请先选择策略 ID"); return; }
      triggerJob("/api/jobs/wf06_trigger", {
        strategy_id: sid,
        report_text: $("wf06-report-text").value,
      });
    });
    $("btn-run-wf09").addEventListener("click", async () => {
      try {
        const res = await apiFetch("/api/jobs/wf09_enqueue", {
          method: "POST",
          body: JSON.stringify({
            strategy_id: $("wf09-strategy-id").value,
            target_agent: $("wf09-agent").value,
            stage: "G0",
            task: $("wf09-task").value,
          }),
        });
        $("workbench-section").classList.remove("hidden");
        $("wb-cmd").textContent = "INSERT INTO research_queue (WF-09)";
        $("wb-status-badge").textContent = "已入队";
        $("wb-status-badge").className = "badge green";
        state.lastTerminalText = JSON.stringify(res, null, 2);
        state.lastReportMd = `### WF-09 任务已成功入队\n\n- Job ID: \`${res.queued?.job_id}\`\n- 目标角色: \`${res.queued?.target_agent}\`\n- 状态: \`${res.queued?.status}\`（将在 <= 2 分钟内被 Mac 算力队列消费）`;
        $("wb-terminal-pane").textContent = state.lastTerminalText;
        applyWorkbenchTab("split");
        loadN8nStatus();
      } catch (err) {
        alert("任务入队失败: " + err.message);
      }
    });

    // 智能体审计按钮
    $("btn-run-audit").addEventListener("click", () => {
      triggerJob("/api/jobs/aaia_audit", { days: Number($("audit-days").value || 30) });
    });
    $("btn-run-explain").addEventListener("click", () => {
      const rawId = $("exp-trace-id").value.trim();
      const isJob = rawId.startsWith("job_");
      triggerJob("/api/jobs/explain_decision", {
        strategy_id: $("exp-strategy-id").value.trim(),
        trace_id: isJob ? "" : rawId,
        job_id: isJob ? rawId : "",
        date: $("exp-date").value || "",
        workflow: $("exp-workflow").value,
        latest: 3,
        ai_summary: $("exp-ai-summary").checked,
      });
    });
    $("btn-run-explain-latest").addEventListener("click", () => {
      triggerJob("/api/jobs/explain_decision", { latest: 3, ai_summary: $("exp-ai-summary").checked });
    });

    // 复制输出
    $("btn-copy-output").addEventListener("click", async () => {
      const txt = state.wbTab === "json" ? state.lastReportJson : (state.wbTab === "report" ? state.lastReportMd : state.lastTerminalText);
      try {
        await navigator.clipboard.writeText(txt || "");
        $("btn-copy-output").textContent = "已复制";
        setTimeout(() => { $("btn-copy-output").textContent = "复制输出"; }, 1200);
      } catch {
        alert("浏览器不允许自动剪贴板，请手动选中复制。");
      }
    });

    // CIO 终审弹窗
    const closeSignoff = () => {
      $("signoff-modal").classList.add("hidden");
      $("signoff-error").classList.add("hidden");
    };
    $("btn-open-signoff-modal").addEventListener("click", () => {
      loadN8nStatus();
      $("so-confirm-phrase").value = "";
      $("signoff-error").classList.add("hidden");
      $("signoff-modal").classList.remove("hidden");
    });
    $("btn-close-signoff").addEventListener("click", closeSignoff);
    $("btn-cancel-signoff").addEventListener("click", closeSignoff);
    $("btn-submit-signoff").addEventListener("click", async () => {
      const sid = $("so-strategy-id").value;
      const reason = $("so-reason").value.trim();
      const phrase = $("so-confirm-phrase").value.trim();
      const errBox = $("signoff-error");
      if (!sid || reason.length < 4) {
        errBox.textContent = "请选择策略 ID 并填写至少 4 字的审批理由。";
        errBox.classList.remove("hidden");
        return;
      }
      const capRaw = $("so-capital-cap").value.trim();
      closeSignoff();
      await triggerJob("/api/jobs/cio_signoff", {
        strategy_id: sid,
        decision: $("so-decision").value,
        reason,
        trace_id: $("so-trace-id").value.trim(),
        capital_cap: capRaw ? Number(capRaw) : null,
        promote_g5: $("so-promote-g5").checked,
        override_veto: $("so-override-veto").checked,
        confirm_phrase: phrase,
      });
    });

    // 顶栏 L0 胶囊与同步按钮
    const pillL0 = $("pill-l0");
    if (pillL0) pillL0.addEventListener("click", () => switchView("global-risk"));

    const btnSyncInc = $("btn-l0-sync-inc");
    if (btnSyncInc) {
      btnSyncInc.addEventListener("click", () => triggerJob("/api/jobs/frm_sync", { mode: "incremental", days: 14 }));
    }
    const btnSyncBack = $("btn-l0-sync-backfill");
    if (btnSyncBack) {
      btnSyncBack.addEventListener("click", () => {
        if (!window.confirm("确认执行 L0 全球风险全量历史回补（2019–至今约 1800 天）？该操作幂等且安全，耗时约 5–15 秒。")) return;
        triggerJob("/api/jobs/frm_sync", { mode: "backfill", days: 2500 });
      });
    }

    const presetSel = $("mac-llm-preset");
    if (presetSel) {
      const syncPresetFields = () => {
        const p = presetSel.value;
        const customRow = $("mac-llm-custom-row");
        if (customRow) customRow.classList.toggle("hidden", Boolean(p));
      };
      presetSel.addEventListener("change", syncPresetFields);
      syncPresetFields();
    }
    const btnMacApply = $("btn-mac-llm-apply");
    if (btnMacApply) btnMacApply.addEventListener("click", handleMacLlmSwitch);
    const btnCopyCli = $("btn-copy-mac-cli");
    if (btnCopyCli) {
      btnCopyCli.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText($("mac-llm-cli-cmd").textContent || "");
          btnCopyCli.textContent = "已复制 ✓";
          setTimeout(() => { btnCopyCli.textContent = "复制本机命令"; }, 1800);
        } catch {
          btnCopyCli.textContent = "请手动复制";
        }
      });
    }

    const doLogin = async (ev) => {
      if (ev) ev.preventDefault();
      const errBox = $("login-error");
      errBox.classList.add("hidden");
      try {
        const res = await apiFetch("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ username: $("login-user").value, password: $("login-pass").value }),
        });
        $("login-modal").classList.add("hidden");
        $("user-badge").textContent = `Human CIO (${res.user}) · 已认证`;
        bootstrapData();
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove("hidden");
      }
    };
    const loginForm = $("login-form");
    if (loginForm) loginForm.addEventListener("submit", doLogin);
    else $("btn-do-login").addEventListener("click", doLogin);
    $("btn-logout").addEventListener("click", async () => {
      await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
      $("user-badge").textContent = "Human CIO · 未登录";
      $("login-modal").classList.remove("hidden");
    });
  }

  /* ---- 暴露宿主能力给独立风险控制面模块 risk_module.js ---- */
  function followJob(jobSummary) {
    if (!jobSummary || !jobSummary.job_id) return;
    $("wb-cmd").textContent = jobSummary.cmd_display || jobSummary.title || jobSummary.action;
    $("wb-status-badge").textContent = "运行中...";
    $("wb-status-badge").className = "badge blue";
    $("workbench-section").classList.remove("hidden");
    state.activeJobId = jobSummary.job_id;
    if (state.pollTimer) clearInterval(state.pollTimer);
    const poll = async () => {
      const detail = await apiFetch(`/api/jobs/${encodeURIComponent(jobSummary.job_id)}`);
      $("wb-terminal-pane").textContent = detail.output || "(等待日志...)";
      if (detail.status !== "running") {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        const ok = detail.status === "succeeded";
        $("wb-status-badge").textContent = ok ? "执行成功" : `失败 (exit ${detail.exit_code})`;
        $("wb-status-badge").className = ok ? "badge green" : "badge red";
        if (window.RiskControlModule) window.RiskControlModule.refresh(true);
        loadArchives();
      }
    };
    poll();
    state.pollTimer = setInterval(poll, 1200);
  }

  window.QuantConsoleHost = {
    apiFetch,
    escapeHtml,
    renderSafeMarkdown,
    triggerJob,
    followJob,
    switchView,
  };

  async function loadL0Summary() {
    if (window.RiskControlModule) {
      await window.RiskControlModule.refreshBanner();
    }
  }

  async function handleMacLlmSwitch() {
    const btn = $("btn-mac-llm-apply");
    const role = $("mac-llm-role").value;
    const preset = $("mac-llm-preset").value;
    const payload = {
      role,
      preset,
      provider: $("mac-llm-provider").value,
      model: $("mac-llm-model").value,
      reasoning_effort: $("mac-llm-effort").value,
      restart: true,
    };
    const msgEl = $("mac-llm-status-msg");
    if (btn) { btn.disabled = true; btn.textContent = "正在切换并重启网关..."; }
    if (msgEl) msgEl.textContent = "正在提交模型切换请求...";
    try {
      const res = await apiFetch("/api/mac/llm/switch", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (msgEl) msgEl.textContent = res.message || "切换完成";
      if (res.cli_command && $("mac-llm-cli-box") && $("mac-llm-cli-cmd")) {
        $("mac-llm-cli-cmd").textContent = res.cli_command;
        $("mac-llm-cli-box").classList.toggle("hidden", Boolean(res.applied_remote));
      }
      await loadHermesHealth();
    } catch (err) {
      if (msgEl) msgEl.textContent = `切换失败: ${err.message}`;
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "✓ 应用并切换 Mac 席位模型"; }
    }
  }

  /* ---- P4 执行与对账监控（纯只读 + 严格 textContent 渲染防 XSS） ---- */
  function _p4TextCell(text, cls) {
    const td = document.createElement("td");
    if (cls) td.className = cls;
    td.textContent = text == null || text === "" ? "--" : String(text);
    return td;
  }

  function _p4EmptyRow(tbodyId, colSpan, message) {
    const tbody = $(tbodyId);
    if (!tbody) return;
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = colSpan;
    td.className = "card-sub";
    td.textContent = message;
    tr.appendChild(td);
    tbody.replaceChildren(tr);
  }

  function _p4ShortTs(ts) {
    if (!ts) return "--";
    return String(ts).replace("T", " ").slice(0, 19);
  }

  function _p4FmtNum(val, digits = 2) {
    if (val == null || val === "") return "--";
    const num = Number(val);
    if (!Number.isFinite(num)) return "--";
    return num.toFixed(digits);
  }

  async function loadExecutionSummary() {
    const badge = $("p4-exec-badge");
    const navBadge = $("nav-p4-badge");
    const notice = $("p4-exec-notice");
    try {
      const data = await apiFetch("/api/execution/summary?limit=30");
      const ready = Boolean(data && data.p4_ready);
      if (!ready) {
        if (badge) {
          badge.className = "badge amber";
          badge.textContent = "只读 · 未迁移";
        }
        if (navBadge) {
          navBadge.className = "nav-badge amber";
          navBadge.textContent = "待迁移";
        }
        if (notice) {
          notice.classList.remove("hidden");
          notice.textContent = data && data.error
            ? `P4 监控只读降级：${data.error}`
            : "P4 数据库表尚未迁移，当前以只读降级模式运行（不影响其他总览功能）。";
        }
        $("p4-port-status").textContent = "未就绪";
        $("p4-port-status-badge").className = "badge amber";
        $("p4-port-status-badge").textContent = "PENDING";
        $("p4-port-foot").textContent = "待执行 P4 DDL";
        $("p4-avg-slip").textContent = "--";
        $("p4-deal-count-foot").textContent = "成交笔数 0";
        $("p4-total-swap").textContent = "--";
        $("p4-tca-cost-foot").textContent = "佣金 -- · 净盈亏 --";
        $("p4-rec-drift").textContent = "--";
        $("p4-rec-badge").className = "badge";
        $("p4-rec-foot").textContent = "裸奔 SL -- · 孤儿单 --";
        _p4EmptyRow("p4-risk-tbody", 6, "P4 表未迁移，暂无风控状态。");
        _p4EmptyRow("p4-intents-tbody", 7, "P4 表未迁移，暂无执行意图。");
        _p4EmptyRow("p4-deals-tbody", 8, "P4 表未迁移，暂无成交 TCA。");
        _p4EmptyRow("p4-reconciles-tbody", 6, "P4 表未迁移，暂无对账记录。");
        return;
      }

      if (notice) {
        notice.classList.add("hidden");
        notice.textContent = "";
      }

      const risks = Array.isArray(data.portfolio_risk_states) ? data.portfolio_risk_states : [];
      const intents = Array.isArray(data.recent_intents) ? data.recent_intents : [];
      const deals = Array.isArray(data.recent_deals) ? data.recent_deals : [];
      const reconciles = Array.isArray(data.recent_reconciles) ? data.recent_reconciles : [];
      const tca = data.tca_summary || {};

      const portRow = risks.find((r) => r.scope_key === "PORTFOLIO") || risks[0] || null;
      const portStatus = portRow ? String(portRow.status || "UNKNOWN") : "EMPTY";
      const portCls = portStatus === "ACTIVE" ? "green" : (portStatus === "FROZEN" ? "red" : "amber");
      $("p4-port-status").textContent = portStatus;
      $("p4-port-status-badge").className = `badge ${portCls}`;
      $("p4-port-status-badge").textContent = portRow ? String(portRow.scope_key) : "NO DATA";
      $("p4-port-foot").textContent = portRow
        ? `DD ${_p4FmtNum(portRow.current_dd_pct, 2)}% · ${String(portRow.reason || "正常")}`
        : "暂无 PORTFOLIO 风控记录";

      const slipVal = tca.avg_slippage_points;
      $("p4-avg-slip").textContent = slipVal == null ? "--" : `${_p4FmtNum(slipVal, 2)} pts`;
      $("p4-deal-count-foot").textContent = `统计笔数 ${Number(tca.deal_count || 0)}`;
      $("p4-total-swap").textContent = _p4FmtNum(tca.total_swap, 2);
      $("p4-tca-cost-foot").textContent = `佣金 ${_p4FmtNum(tca.total_commission, 2)} · 盈亏 ${_p4FmtNum(tca.total_profit, 2)}`;

      const latestRec = reconciles[0] || null;
      const driftCount = latestRec ? Number(latestRec.drift_count || 0) : null;
      const nakedCount = latestRec ? Number(latestRec.naked_sl_count || 0) : null;
      const orphanCount = latestRec ? Number(latestRec.orphan_count || 0) : null;
      const recHasIssue = latestRec && (driftCount > 0 || nakedCount > 0 || orphanCount > 0);
      $("p4-rec-drift").textContent = latestRec ? String(driftCount) : "--";
      $("p4-rec-badge").className = `badge ${!latestRec ? "" : (recHasIssue ? "red" : "green")}`;
      $("p4-rec-foot").textContent = latestRec
        ? `裸奔 SL ${nakedCount} · 孤儿单 ${orphanCount} · ${_p4ShortTs(latestRec.ts)}`
        : "暂无对账记录";

      const isAlert = portStatus === "FROZEN" || Boolean(recHasIssue);
      const isWarn = !isAlert && portStatus !== "ACTIVE";
      if (badge) {
        badge.className = `badge ${isAlert ? "red" : (isWarn ? "amber" : "green")}`;
        badge.textContent = isAlert ? "只读 · 告警" : (isWarn ? "只读 · 注意" : "只读 · 正常");
      }
      if (navBadge) {
        navBadge.className = `nav-badge ${isAlert ? "red" : (isWarn ? "amber" : "green")}`;
        navBadge.textContent = isAlert ? "告警" : (isWarn ? "待机" : "正常");
      }

      const riskBody = $("p4-risk-tbody");
      if (risks.length === 0) {
        _p4EmptyRow("p4-risk-tbody", 6, "暂无风控态记录。");
      } else if (riskBody) {
        const frag = document.createDocumentFragment();
        risks.forEach((r) => {
          const tr = document.createElement("tr");
          tr.appendChild(_p4TextCell(r.scope_key, "mono"));
          tr.appendChild(_p4TextCell(r.status));
          tr.appendChild(_p4TextCell(_p4FmtNum(r.current_dd_pct, 2), "mono"));
          tr.appendChild(_p4TextCell(_p4FmtNum(r.hwm_equity, 2), "mono"));
          tr.appendChild(_p4TextCell(r.reason || "--"));
          tr.appendChild(_p4TextCell(_p4ShortTs(r.updated_at), "mono"));
          frag.appendChild(tr);
        });
        riskBody.replaceChildren(frag);
      }

      const intentBody = $("p4-intents-tbody");
      if (intents.length === 0) {
        _p4EmptyRow("p4-intents-tbody", 7, "暂无执行意图记录。");
      } else if (intentBody) {
        const frag = document.createDocumentFragment();
        intents.forEach((it) => {
          const tr = document.createElement("tr");
          tr.appendChild(_p4TextCell(_p4ShortTs(it.created_at), "mono"));
          tr.appendChild(_p4TextCell(it.strategy_id, "mono"));
          tr.appendChild(_p4TextCell(it.symbol, "mono"));
          tr.appendChild(_p4TextCell(it.action));
          tr.appendChild(_p4TextCell(_p4FmtNum(it.target_lots, 2), "mono"));
          tr.appendChild(_p4TextCell(it.status));
          tr.appendChild(_p4TextCell(it.trace_id || "--", "mono"));
          frag.appendChild(tr);
        });
        intentBody.replaceChildren(frag);
      }

      const dealBody = $("p4-deals-tbody");
      if (deals.length === 0) {
        _p4EmptyRow("p4-deals-tbody", 8, "暂无真实成交记录。");
      } else if (dealBody) {
        const frag = document.createDocumentFragment();
        deals.forEach((d) => {
          const tr = document.createElement("tr");
          tr.appendChild(_p4TextCell(_p4ShortTs(d.deal_time), "mono"));
          tr.appendChild(_p4TextCell(d.symbol, "mono"));
          tr.appendChild(_p4TextCell(d.side));
          tr.appendChild(_p4TextCell(_p4FmtNum(d.volume, 2), "mono"));
          tr.appendChild(_p4TextCell(_p4FmtNum(d.expected_price, 5), "mono"));
          tr.appendChild(_p4TextCell(_p4FmtNum(d.exec_price, 5), "mono"));
          tr.appendChild(_p4TextCell(_p4FmtNum(d.slippage_points, 2), "mono"));
          tr.appendChild(_p4TextCell(_p4FmtNum(d.swap, 2), "mono"));
          frag.appendChild(tr);
        });
        dealBody.replaceChildren(frag);
      }

      const recBody = $("p4-reconciles-tbody");
      if (reconciles.length === 0) {
        _p4EmptyRow("p4-reconciles-tbody", 6, "暂无三向对账记录。");
      } else if (recBody) {
        const frag = document.createDocumentFragment();
        reconciles.forEach((rc) => {
          const tr = document.createElement("tr");
          tr.appendChild(_p4TextCell(_p4ShortTs(rc.ts), "mono"));
          tr.appendChild(_p4TextCell(rc.drift_count, "mono"));
          tr.appendChild(_p4TextCell(rc.naked_sl_count, "mono"));
          tr.appendChild(_p4TextCell(rc.orphan_count, "mono"));
          tr.appendChild(_p4TextCell(rc.auto_action || "--"));
          tr.appendChild(_p4TextCell(rc.resolved ? "是" : "否"));
          frag.appendChild(tr);
        });
        recBody.replaceChildren(frag);
      }
    } catch (err) {
      if (badge) {
        badge.className = "badge red";
        badge.textContent = "只读 · 加载失败";
      }
      if (navBadge) {
        navBadge.className = "nav-badge red";
        navBadge.textContent = "异常";
      }
      if (notice) {
        notice.classList.remove("hidden");
        notice.textContent = `加载 P4 执行摘要失败: ${err && err.message ? err.message : String(err)}`;
      }
    }
  }

  async function bootstrapData() {
    await Promise.allSettled([loadOverview(), loadL0Summary(), loadExecutionSummary(), loadHermesHealth(), loadN8nStatus(), loadArchives()]);
  }

  async function init() {
    bindEvents();
    if (window.RiskControlModule) window.RiskControlModule.init();
    try {
      const me = await apiFetch("/api/auth/me");
      if (!me || !me.authenticated) {
        $("login-modal").classList.remove("hidden");
        return;
      }
      $("user-badge").textContent = `Human CIO (${me.user}) · 已认证`;
      if (me.n8n_public_url) $("btn-top-n8n").href = me.n8n_public_url;
      await bootstrapData();
    } catch {
      $("login-modal").classList.remove("hidden");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();

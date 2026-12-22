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
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    ["overview", "global-risk", "hermes", "n8n", "infra", "pipeline", "audit"].forEach((v) => {
      const el = $(`view-${v}`);
      if (el) el.classList.toggle("hidden", v !== viewName);
    });
    // 总览与智能体矩阵保持清爽；全球风险页与其他功能页展示统一工作台（承接同步/脚本实时日志）
    const showWb = viewName !== "overview" && viewName !== "hermes";
    $("workbench-section").classList.toggle("hidden", !showWb);

    if (viewName === "overview") { loadOverview(); loadL0Summary(); }
    if (viewName === "global-risk") { loadL0Summary(); loadL0History(0); loadL0Snapshots(); }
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

      const renderTile = (a) => `
        <div class="agent-tile ${a.online ? "" : "offline"}">
          <div class="agent-tile-head">
            <span class="agent-name"><span class="dot ${a.online ? "green" : "amber"}"></span>${escapeHtml(a.name)}</span>
            <span class="agent-lat ${a.online ? "" : "offline"}">${a.online ? `${a.latency_ms}ms` : "离线/休眠"}</span>
          </div>
          <div class="agent-meta">${escapeHtml(a.role_cn)} · <span class="mono">:${a.port}</span></div>
          <div class="agent-model">${escapeHtml(a.model_id)}</div>
        </div>
      `;

      $("hermes-nuc-grid").innerHTML = data.agents.filter((a) => a.node === "NUC").map(renderTile).join("");
      $("hermes-mac-grid").innerHTML = data.agents.filter((a) => a.node === "MAC").map(renderTile).join("");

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
      if (kind === "task") {
        state.lastReportMd = "";
        state.lastTerminalText = r.content || "";
        state.lastReportJson = "";
        $("wb-terminal-pane").textContent = state.lastTerminalText;
        applyWorkbenchTab("terminal");
      } else {
        state.lastReportMd = r.content || "";
        state.lastReportJson = r.json_content || "";
        state.lastTerminalText = `归档文件: ${r.filename}\n大小: ${(r.content || "").length} 字符`;
        $("wb-terminal-pane").textContent = state.lastTerminalText;
        applyWorkbenchTab("report");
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
            loadL0Summary();
            loadL0History(0);
            loadL0Snapshots();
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
      loadN8nStatus();
      loadArchives();
    });
    $("btn-refresh-overview").addEventListener("click", loadOverview);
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

    // 登录 / 登出
    const pillL0 = $("pill-l0");
    if (pillL0) pillL0.addEventListener("click", () => switchView("global-risk"));

    document.querySelectorAll("#l0-range-group .l0-range-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#l0-range-group .l0-range-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        l0State.days = Number(btn.dataset.days || 180);
        l0State.startDate = "";
        l0State.endDate = "";
        if ($("l0-filter-start")) $("l0-filter-start").value = "";
        if ($("l0-filter-end")) $("l0-filter-end").value = "";
        loadL0History(0);
      });
    });

    const btnL0Apply = $("btn-l0-apply-filter");
    if (btnL0Apply) {
      btnL0Apply.addEventListener("click", () => {
        l0State.regime = $("l0-filter-regime").value;
        l0State.startDate = $("l0-filter-start").value;
        l0State.endDate = $("l0-filter-end").value;
        loadL0History(0);
      });
    }
    const btnL0Ref = $("btn-l0-refresh");
    if (btnL0Ref) btnL0Ref.addEventListener("click", () => { loadL0Summary(); loadL0History(l0State.offset); loadL0Snapshots(); });
    const btnL0Prev = $("btn-l0-prev");
    if (btnL0Prev) btnL0Prev.addEventListener("click", () => loadL0History(Math.max(0, l0State.offset - l0State.limit)));
    const btnL0Next = $("btn-l0-next");
    if (btnL0Next) btnL0Next.addEventListener("click", () => loadL0History(l0State.offset + l0State.limit));

    const tabHist = $("btn-l0-tab-history");
    const tabSnap = $("btn-l0-tab-snapshots");
    if (tabHist && tabSnap) {
      tabHist.addEventListener("click", () => {
        l0State.tab = "history";
        tabHist.classList.add("active");
        tabSnap.classList.remove("active");
        $("l0-panel-history").classList.remove("hidden");
        $("l0-panel-snapshots").classList.add("hidden");
        $("l0-table-count").textContent = `共 ${l0State.total} 条因果日频记录`;
      });
      tabSnap.addEventListener("click", () => {
        l0State.tab = "snapshots";
        tabSnap.classList.add("active");
        tabHist.classList.remove("active");
        $("l0-panel-snapshots").classList.remove("hidden");
        $("l0-panel-history").classList.add("hidden");
        loadL0Snapshots();
      });
    }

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

    const doLogin = async () => {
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
    $("btn-do-login").addEventListener("click", doLogin);
    $("login-pass").addEventListener("keydown", (e) => { if (e.key === "Enter") doLogin(); });
    $("btn-logout").addEventListener("click", async () => {
      await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
      $("user-badge").textContent = "Human CIO · 未登录";
      $("login-modal").classList.remove("hidden");
    });
  }

  /* ---- P3.6 L0 全球风险历史记录与 Mac 模型切换 ---- */
  const l0State = { days: 180, regime: "ALL", startDate: "", endDate: "", limit: 50, offset: 0, total: 0, tab: "history" };

  function regimeBadgeClass(regime) {
    const r = String(regime || "").toUpperCase();
    if (r === "NORMAL") return "green";
    if (r === "FRAGILE") return "amber";
    if (r === "STRESS" || r === "CRISIS") return "red";
    return "";
  }

  function updateL0ExportLink() {
    const el = $("link-l0-export-csv");
    if (!el) return;
    const qs = new URLSearchParams({
      days: String(l0State.days),
      regime: l0State.regime,
      start_date: l0State.startDate,
      end_date: l0State.endDate,
    });
    el.href = `/api/l0/history/export.csv?${qs.toString()}`;
  }

  async function loadL0Summary() {
    try {
      const d = await apiFetch("/api/l0/summary");
      const active = d.active || null;
      const db = d.db || {};
      const hm = db.history_meta || {};
      const sm = db.snapshot_meta || {};

      // 更新顶部 L0 遥测徽章与左侧菜单徽章
      const pill = $("pill-l0");
      const navBadge = $("nav-l0-badge");
      if (active && active.regime) {
        const rc = regimeBadgeClass(active.regime);
        const dotCls = rc === "green" ? "green" : (rc === "amber" ? "amber" : "red");
        if (pill) {
          pill.className = `telemetry-pill telemetry-pill-btn mono ${rc === "green" ? "ok" : (rc === "amber" ? "warn" : "err")}`;
          pill.innerHTML = `<span class="dot ${dotCls}"></span>L0: ${escapeHtml(active.regime)} ${Number(active.composite_stress_score ?? 0).toFixed(1)}`;
        }
        if (navBadge) {
          navBadge.textContent = String(active.regime);
          navBadge.className = `nav-badge ${rc === "amber" ? "amber" : ""}`;
        }
      } else if (pill) {
        pill.className = "telemetry-pill telemetry-pill-btn mono warn";
        pill.innerHTML = `<span class="dot amber"></span>L0: 待同步`;
      }

      const srcBadge = $("l0-source-badge");
      if (srcBadge) {
        const srcText = d.source === "FRM_LIVE_8703" ? "实时直连 :8703" : (d.source === "PG_SNAPSHOT_FALLBACK" ? "数据库归档回退" : "待初始化同步");
        srcBadge.textContent = srcText;
        srcBadge.className = d.live_connected ? "badge green" : "badge amber";
      }

      if ($("l0-kpi-regime")) {
        const reg = active?.regime || "UNINITIALIZED";
        $("l0-kpi-regime").textContent = reg;
        $("l0-kpi-regime").className = `kpi-value ${regimeBadgeClass(reg)}`;
        $("l0-kpi-trust").textContent = active?.data_trust_status || (d.live_connected ? "LIVE" : "PG_CACHE");
        $("l0-kpi-trust").className = `badge ${active?.data_trust_status === "VERIFIED_LIVE" ? "green" : "amber"}`;
        $("l0-kpi-score").textContent = active
          ? `压力分 ${Number(active.composite_stress_score ?? 0).toFixed(1)} / 100 · 5d 斜率 ${Number(active.stress_slope_5d ?? 0) >= 0 ? "+" : ""}${Number(active.stress_slope_5d ?? 0).toFixed(1)}`
          : "尚未写入 L0 数据，请点击右上角同步";
        $("l0-kpi-scale").textContent = active ? `${Number(active.global_position_scale ?? 1).toFixed(2)}x` : "--";
        $("l0-kpi-hash").textContent = `Snapshot #${active?.snapshot_hash || "--"}`;
        $("l0-kpi-days").textContent = `${hm.total_days || 0} 天`;
        $("l0-kpi-range").textContent = hm.min_date ? `${hm.min_date} ~ ${hm.max_date}` : "点击「全量历史回补」拉取 2019–至今";
        $("l0-kpi-snaps").textContent = `${sm.total_snapshots || 0} 条`;
        $("l0-kpi-transitions").textContent = `体制跳变记录 ${sm.regime_transitions || 0} 次`;
      }

      // 渲染 6 大资产桶通用风险闸门
      const bGrid = $("l0-bucket-grid");
      if (bGrid) {
        const gates = (d.live_gate && d.live_gate.bucket_risk_gates) || (db.latest_snapshot && db.latest_snapshot.bucket_risk_gates) || [];
        if (Array.isArray(gates) && gates.length > 0) {
          bGrid.innerHTML = gates.map((g) => {
            const sc = Number(g.bucket_position_scale ?? 1);
            const cls = g.bucket_halt_recommended || sc <= 0.25 ? "danger" : (sc <= 0.6 ? "warn" : "");
            return `
              <div class="bucket-card ${cls}">
                <div class="bucket-title">${escapeHtml(g.bucket)}</div>
                <div class="bucket-scale">${sc.toFixed(2)}x</div>
                <div class="bucket-meta">均 ES ${Number(g.avg_es_1d_pct ?? 0).toFixed(2)}% · ${g.asset_count || 0} 标的</div>
                <div class="bucket-meta">${g.bucket_halt_recommended ? "⚠ 建议禁行" : "✓ 放行受控"}</div>
              </div>
            `;
          }).join("");
        } else if (db.latest_history && db.latest_history.bucket_scales && Object.keys(db.latest_history.bucket_scales).length > 0) {
          bGrid.innerHTML = Object.entries(db.latest_history.bucket_scales).map(([k, v]) => {
            const sc = Number(v);
            const cls = sc <= 0.25 ? "danger" : (sc <= 0.6 ? "warn" : "");
            return `
              <div class="bucket-card ${cls}">
                <div class="bucket-title">${escapeHtml(k)}</div>
                <div class="bucket-scale">${sc.toFixed(2)}x</div>
                <div class="bucket-meta">来自因果历史最新日</div>
              </div>
            `;
          }).join("");
        } else {
          bGrid.innerHTML = `<div class="card-sub" style="grid-column:1/-1;">尚未采集到 6 大资产桶数据；请确认 NUC Global FRM (:8703) 已更新并点击上方「增量同步」或「全量历史回补」。</div>`;
        }
      }
    } catch (err) {
      console.error("loadL0Summary failed:", err);
    }
  }

  function renderL0SvgChart(points) {
    const svg = $("l0-chart-svg");
    if (!svg) return;
    const W = 920, H = 220, padL = 42, padR = 16, padT = 14, padB = 26;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const yFor = (score) => padT + plotH * (1 - Math.max(0, Math.min(100, Number(score || 0))) / 100);
    const guides = [
      { v: 75, label: "75 CRISIS", color: "#dc2626" },
      { v: 55, label: "55 STRESS", color: "#b45309" },
      { v: 38, label: "38 FRAGILE", color: "#1d4ed8" },
    ];
    let html = "";
    guides.forEach((g) => {
      const y = yFor(g.v).toFixed(1);
      html += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="${g.color}" stroke-dasharray="4 4" stroke-opacity="0.55" stroke-width="1"/>`;
      html += `<text x="4" y="${Number(y) + 3}" font-size="10" fill="${g.color}" font-family="ui-monospace,monospace">${g.v}</text>`;
    });
    html += `<line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="#bcc6d4" stroke-width="1"/>`;

    if (!Array.isArray(points) || points.length === 0) {
      html += `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" font-size="13" fill="#64748b">暂无历史序列数据（点击「全量历史回补」拉取 2019–至今因果序列）</text>`;
      svg.innerHTML = html;
      return;
    }

    const n = points.length;
    const xFor = (i) => (n === 1 ? padL + plotW / 2 : padL + (i / (n - 1)) * plotW);
    const polyPts = points.map((p, i) => `${xFor(i).toFixed(1)},${yFor(p.composite_stress_score).toFixed(1)}`).join(" ");
    const areaPts = `${xFor(0).toFixed(1)},${(padT + plotH).toFixed(1)} ${polyPts} ${xFor(n - 1).toFixed(1)},${(padT + plotH).toFixed(1)}`;
    html += `<polygon points="${areaPts}" fill="#1d4ed8" fill-opacity="0.09"/>`;
    html += `<polyline points="${polyPts}" fill="none" stroke="#111317" stroke-width="1.8" stroke-linejoin="round"/>`;

    // 标出 STRESS/CRISIS 峰值点及首尾日期
    const step = Math.max(1, Math.floor(n / 80));
    for (let i = 0; i < n; i += step) {
      const p = points[i];
      if (p.regime === "CRISIS" || p.regime === "STRESS") {
        const c = p.regime === "CRISIS" ? "#dc2626" : "#b45309";
        html += `<circle cx="${xFor(i).toFixed(1)}" cy="${yFor(p.composite_stress_score).toFixed(1)}" r="2.6" fill="${c}"><title>${escapeHtml(p.ref_date)} · ${escapeHtml(p.regime)} · ${p.composite_stress_score}</title></circle>`;
      }
    }
    const last = points[n - 1];
    html += `<circle cx="${xFor(n - 1).toFixed(1)}" cy="${yFor(last.composite_stress_score).toFixed(1)}" r="4" fill="#1d4ed8"><title>${escapeHtml(last.ref_date)} · ${escapeHtml(last.regime)} · ${last.composite_stress_score}</title></circle>`;

    const labelIdxs = n >= 4 ? [0, Math.floor(n / 3), Math.floor((2 * n) / 3), n - 1] : [0, n - 1];
    labelIdxs.forEach((idx, k) => {
      const anchor = k === 0 ? "start" : (k === labelIdxs.length - 1 ? "end" : "middle");
      html += `<text x="${xFor(idx).toFixed(1)}" y="${H - 6}" text-anchor="${anchor}" font-size="10" fill="#64748b" font-family="ui-monospace,monospace">${escapeHtml(points[idx].ref_date)}</text>`;
    });
    svg.innerHTML = html;
  }

  async function loadL0History(offset = 0) {
    l0State.offset = Math.max(0, offset);
    updateL0ExportLink();
    try {
      const qs = new URLSearchParams({
        days: String(l0State.days),
        regime: l0State.regime,
        start_date: l0State.startDate,
        end_date: l0State.endDate,
        limit: String(l0State.limit),
        offset: String(l0State.offset),
      });
      const d = await apiFetch(`/api/l0/history?${qs.toString()}`);
      l0State.total = Number(d.total || 0);
      const rows = d.rows || [];
      renderL0SvgChart(d.chart_series || []);
      if ($("l0-table-count") && l0State.tab === "history") {
        $("l0-table-count").textContent = `共 ${l0State.total} 条因果日频记录`;
      }
      const tbody = $("l0-history-tbody");
      if (tbody) {
        if (rows.length === 0) {
          tbody.innerHTML = `<tr><td colspan="13" class="card-sub">当前筛选条件下暂无记录（请确认已初始化表并执行一次回补同步）。</td></tr>`;
        } else {
          const fmt = (v, suf = "") => (v === null || v === undefined ? "--" : `${v}${suf}`);
          tbody.innerHTML = rows.map((r) => `
            <tr>
              <td class="mono">${escapeHtml(r.ref_date)}</td>
              <td class="mono" style="color:var(--text-muted);">${escapeHtml(r.release_time)}</td>
              <td><span class="badge ${regimeBadgeClass(r.regime)}">${escapeHtml(r.regime)}</span></td>
              <td class="mono"><strong>${fmt(r.composite_stress_score)}</strong></td>
              <td class="mono">${r.stress_slope_5d >= 0 ? "+" : ""}${fmt(r.stress_slope_5d)}</td>
              <td class="mono">${Number(r.global_position_scale ?? 0).toFixed(2)}x</td>
              <td class="mono">${fmt(r.spy_ewma_es_975_pct, "%")}</td>
              <td class="mono">${fmt(r.vix_term_ratio)}</td>
              <td class="mono">${fmt(r.move)}</td>
              <td class="mono">${fmt(r.hy_oas_pct, "%")}</td>
              <td class="mono">${fmt(r.fed_net_liq_bn)}</td>
              <td class="mono">${fmt(r.absorption_ratio_pct, "%")}</td>
              <td class="mono">${fmt(r.carry_unwind_score)}</td>
            </tr>
          `).join("");
        }
      }
      const page = Math.floor(l0State.offset / l0State.limit) + 1;
      const totalPages = Math.max(1, Math.ceil(l0State.total / l0State.limit));
      if ($("l0-page-info")) $("l0-page-info").textContent = `第 ${page} / ${totalPages} 页（每页 ${l0State.limit} 条）`;
      if ($("btn-l0-prev")) $("btn-l0-prev").disabled = l0State.offset <= 0;
      if ($("btn-l0-next")) $("btn-l0-next").disabled = l0State.offset + l0State.limit >= l0State.total;
    } catch (err) {
      console.error("loadL0History failed:", err);
    }
  }

  async function loadL0Snapshots() {
    try {
      const d = await apiFetch("/api/l0/snapshots?limit=100");
      const snaps = d.snapshots || [];
      if ($("l0-table-count") && l0State.tab === "snapshots") {
        $("l0-table-count").textContent = `共 ${d.total || 0} 条不可篡改快照留档`;
      }
      const tbody = $("l0-snapshots-tbody");
      if (!tbody) return;
      if (snaps.length === 0) {
        tbody.innerHTML = `<tr><td colspan="9" class="card-sub">暂无实盘快照留档记录（执行一次同步后自动生成首条不可篡改快照）。</td></tr>`;
        return;
      }
      tbody.innerHTML = snaps.map((s) => `
        <tr>
          <td class="mono">#${s.id}</td>
          <td class="mono">${escapeHtml(s.observed_cst || "")}</td>
          <td class="mono">${escapeHtml(String(s.snapshot_hash || "").slice(0, 12))}</td>
          <td><span class="badge ${s.data_trust_status === "VERIFIED_LIVE" ? "green" : "amber"}">${escapeHtml(s.data_trust_status || "")}</span></td>
          <td>${s.regime_changed ? `<span class="badge red">跳变</span> ` : ""}${escapeHtml(s.prev_regime || "INIT")} → <span class="badge ${regimeBadgeClass(s.regime)}">${escapeHtml(s.regime)}</span></td>
          <td class="mono"><strong>${s.composite_stress_score}</strong></td>
          <td class="mono">${Number(s.global_position_scale ?? 0).toFixed(2)}x</td>
          <td>${s.trading_halt_recommended ? `<span class="badge red">建议停机</span>` : `<span class="badge green">正常放行</span>`}</td>
          <td class="mono">${escapeHtml(s.trigger_source || "")}</td>
        </tr>
      `).join("");
    } catch (err) {
      console.error("loadL0Snapshots failed:", err);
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

  async function bootstrapData() {
    await Promise.allSettled([loadOverview(), loadL0Summary(), loadHermesHealth(), loadN8nStatus(), loadArchives()]);
  }

  async function init() {
    bindEvents();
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

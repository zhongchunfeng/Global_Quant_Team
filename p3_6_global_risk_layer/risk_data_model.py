"""Quant Team 全栈统一风险数据模型 (GlobalRiskModelV1) 与 10 席确定性投影引擎。

设计原则（第一性原理 + KISS + CISA）：
1. 单一真相源：以 Global FRM Systemic Risk Terminal V2 (:8703) 为唯一量化风险算核，
   统一规范化为版本化契约 `risk_model_v1`，同时支持实时态与 PostgreSQL 只追加快照回放。
2. 共享公共基底 (Shared Core) + 席位差异化切片 (Seat-Specific Slice)：
   - 全栈 10 席强制对齐同一份 snapshot_hash、体制、综合压力分、全局乘数、停机红线与 6 大资产桶闸门；
   - 各席位按一/二/三道防线与运维职责，确定性抽取高信噪比专项维度，消除口径漂移与 Token 浪费。
3. 零第三方依赖：纯 Python 标准库实现，供同步脚本、Web 指挥中心 (:8710) 与研究套件共享。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "risk_model_v1"

BUCKET_NORMALIZE_MAP: dict[str, str] = {
    "US_EQUITY": "US_EQUITY",
    "US_SECTOR": "US_EQUITY",
    "GLOBAL_EQUITY": "GLOBAL_EQUITY",
    "US_RATES": "US_RATES",
    "GLOBAL_CREDIT": "GLOBAL_CREDIT",
    "FX": "FX",
    "COMMODITY": "COMMODITY",
}

SHARED_CORE_FIELDS: tuple[dict[str, str], ...] = (
    {"key": "snapshot_hash", "label": "快照指纹 (Snapshot #hash)", "purpose": "锁定全团队同一时间截面，防口径漂移"},
    {"key": "data_trust_status", "label": "数据可信状态 (Data Trust)", "purpose": "识别 VERIFIED_LIVE / PARTIAL_DEGRADED / FAIL_CLOSED"},
    {"key": "regime", "label": "全球系统性风险体制", "purpose": "四档统一体制 NORMAL / FRAGILE / STRESS / CRISIS"},
    {"key": "composite_stress_score", "label": "综合压力分 (0–100) 与 5d 斜率", "purpose": "衡量系统压力绝对水位与恶化加速度"},
    {"key": "global_position_scale", "label": "全局仓位预算乘数", "purpose": "所有策略强制继承的 L0 总仓位缩放系数"},
    {"key": "trading_halt_recommended", "label": "全局停机建议与触发原因", "purpose": "极端危机或严重波动率倒挂红线"},
    {"key": "bucket_risk_gates", "label": "6 大全球资产桶通用风险闸门", "purpose": "跨标的自动继承的资产类别级乘数与禁行开关"},
)

SEAT_SPECS: tuple[dict[str, Any], ...] = (
    {
        "seat_id": "researcher",
        "name_cn": "量化研究员 (Alpha Researcher)",
        "node": "MAC",
        "port": 8651,
        "defense_line": "L1_RESEARCH",
        "mission": "Top-Down Risk-First 策略假设立项、动态候选池筛选与 IS 阶段裸策略 vs L0 总闸 A/B 对照",
        "exclusive_domains": ["PIT 日频因果体制序列", "24 顶点 Rama Cont 典型化事实", "厚尾与杠杆效应畸变筛查"],
        "action_outputs": ["声明策略适用体制区间", "剔除超厚尾/负偏度失真顶点", "严格 PIT (release_time<=bar.time) 回测"],
    },
    {
        "seat_id": "constructor",
        "name_cn": "组合构建师 (Portfolio Constructor)",
        "node": "MAC",
        "port": 8652,
        "defense_line": "L1_RESEARCH",
        "mission": "围绕活跃池 (≤12 品种) 控制跨资产极端左尾共振与 6 桶风险预算配比",
        "exclusive_domains": ["Ledoit-Wolf 降噪相关矩阵 Σ*", "Student t-Copula 下尾传染矩阵 λ_L", "PCA 全球吸收率与 CVaR 凸优化参考"],
        "action_outputs": ["剔除高 λ_L 同源宏观共振品种", "分配 6 大资产桶预算权重", "监测系统耦合度吸收率突增"],
    },
    {
        "seat_id": "quantdev",
        "name_cn": "量化开发工程师 (Quant Dev)",
        "node": "MAC",
        "port": 8653,
        "defense_line": "L1_RESEARCH",
        "mission": "将风控总闸、逐标的缩放与异常数据护栏工程化为生产级 Python / MQL5 代码",
        "exclusive_domains": ["逐标的 symbol_overrides 缩放/停机", "FRTB 流动性期限 LH (10–120d)", "数据质量跳变与停滞审计 (NMRF)"],
        "action_outputs": ["硬编码手数乘数与停机熔断钩子", "实现 FRTB 期限风险控制", "异常跳变行情数据清洗守卫"],
    },
    {
        "seat_id": "macro",
        "name_cn": "宏观与全球风险结构分析师 (Macro)",
        "node": "NUC",
        "port": 8648,
        "defense_line": "L1_RESEARCH",
        "mission": "监控 G4 货币管道、主权曲线与期权前瞻左尾偏度，输出 UTC 重大事件禁交易日历",
        "exclusive_domains": ["美元净流动性与 Fed SWPT", "美债曲线/G4 主权 10Y/BTP-Bund", "期权前瞻 (VIX/3M, SKEW, MOVE, OVX) 与日元套息"],
        "action_outputs": ["生成 blackout_events 禁交易窗口", "区分事实与推断并附置信度", "监测跨市场流动性摩擦"],
    },
    {
        "seat_id": "validator",
        "name_cn": "独立模型复核官 (Validator)",
        "node": "NUC",
        "port": 8643,
        "defense_line": "L2_CHALLENGE",
        "mission": "对抗式复核策略与风险模型，专门揪出正态假设低估左尾与多重检验过拟合",
        "exclusive_domains": ["正态低估缺口 (tail_gap_bps = EVT - EWMA)", "GPD 尾部形状参数 ξ", "SR 26-2 99% VaR Kupiec 回测与 NMRF 警告"],
        "action_outputs": ["质疑正态假设低估尾部风险", "核查 Deflated Sharpe 过拟合概率", "提出至少 3 条可复现对抗疑点"],
    },
    {
        "seat_id": "risk",
        "name_cn": "首席风控官 (CRO / Risk)",
        "node": "NUC",
        "port": 8644,
        "defense_line": "L2_CHALLENGE",
        "mission": "全视角系统性风险硬限审查，掌握上线一票否决权与熔断建议权",
        "exclusive_domains": ["24 顶点 GARCH-EVT & FRTB LH-ES", "Merton (1974) 板块违约距离 DD", "SEC 个股/AI 重债信用雷达 (PD/CDS) 与 SIMM 挤压"],
        "action_outputs": ["输出结构化 {veto: true/false} 裁决", "触发极端体制降仓与停机建议", "出具 CRO 每日风险简报"],
    },
    {
        "seat_id": "pm",
        "name_cn": "投资组合经理 (PM)",
        "node": "NUC",
        "port": 8645,
        "defense_line": "OPS_EXEC",
        "mission": "每日 PnL 归因，精准拆解策略 Alpha、滑点成本与 L0 宏观体制降仓影响",
        "exclusive_domains": ["6 桶预算缩放与分散化红利", "历史体制跳变轨迹", "活跃品种映射风险敞口"],
        "action_outputs": ["生成 WF-04 每日运营日结简报", "避免因短期波动擅改参数", "按风险预算动态排定研究优先级"],
    },
    {
        "seat_id": "compliance",
        "name_cn": "合规与审计官 (CISA / CFA)",
        "node": "NUC",
        "port": 8646,
        "defense_line": "L3_AUDIT",
        "mission": "核查 SR 26-2 模型治理、数据血缘、运行时安全红线与只追加快照链不可篡改性",
        "exclusive_domains": ["SR 26-2 14 项模型治理台账", "CISA 运行时安全体检 (非 root/只读/Token)", "只追加快照与审计事件链"],
        "action_outputs": ["输出 {compliant: true/false} 合规门禁", "阻断跳关与未授权参数变更", "审计历史快照链完整性"],
    },
    {
        "seat_id": "cio-advisor",
        "name_cn": "CIO 投委会顾问 (CIO Advisor)",
        "node": "NUC",
        "port": 8647,
        "defense_line": "HITL_ADVISORY",
        "mission": "汇总多防线证据执行事前验尸 (Pre-mortem)，辅助人类 CIO 做出资本配置与下线决策",
        "exclusive_domains": ["历史危机情景压力重演", "三大前瞻反事实冲击推演", "历史体制分布占比与多方联席浓缩包"],
        "action_outputs": ["撰写投委会事前验尸建议书", "明确资本配比与强制下线条件", "严守不得推翻风控硬限否决原则"],
    },
    {
        "seat_id": "sre",
        "name_cn": "交易系统运维值守 (SRE)",
        "node": "NUC",
        "port": 8649,
        "defense_line": "OPS_EXEC",
        "mission": "监控风险数据源鲜度、延迟与接口健康，保障与 MT5 执行桥的故障域严格隔离",
        "exclusive_domains": ["外部数据供应链血缘与延迟 (latency_ms)", "上游降级/失鲜状态监测", "故障域隔离校验 (防误触死人开关)"],
        "action_outputs": ["输出 P0~P2 精简诊断摘要", "处置数据同步滞后或接口降级", "守护 24×7 遥测链路可用性"],
    },
)

SEAT_SPEC_MAP: dict[str, dict[str, Any]] = {s["seat_id"]: s for s in SEAT_SPECS}

METRIC_COVERAGE_MATRIX: tuple[dict[str, Any], ...] = (
    {
        "domain": "共享风控底座 (Regime / 压力分 / 乘数 / 6桶闸门 / Snapshot #hash)",
        "mode": "SHARED_ALL",
        "seats": [s["seat_id"] for s in SEAT_SPECS],
    },
    {
        "domain": "24 顶点 GARCH-EVT ES / FRTB LH-ES 尾部敞口",
        "mode": "MULTI_SEAT",
        "seats": ["risk", "validator", "quantdev", "pm"],
    },
    {
        "domain": "Rama Cont 典型化事实 (Hill α / 偏度 / 超额峰度 / 杠杆相关)",
        "mode": "MULTI_SEAT",
        "seats": ["researcher", "validator", "risk"],
    },
    {
        "domain": "Ledoit-Wolf 相关矩阵 Σ* / t-Copula 下尾 λ_L / PCA 吸收率",
        "mode": "MULTI_SEAT",
        "seats": ["constructor", "risk", "pm"],
    },
    {
        "domain": "G4 流动性管道 (美元净流动性 / SWPT / 美债曲线 / 日元套息 / 期权偏度)",
        "mode": "MULTI_SEAT",
        "seats": ["macro", "risk", "cio-advisor"],
    },
    {
        "domain": "Merton 板块违约距离 DD & SEC EDGAR 个股/AI 重债信用雷达",
        "mode": "SPECIALIZED",
        "seats": ["risk", "cio-advisor"],
    },
    {
        "domain": "CVaR 凸优化 / 历史危机重演 / 前瞻反事实冲击",
        "mode": "MULTI_SEAT",
        "seats": ["constructor", "validator", "cio-advisor", "pm"],
    },
    {
        "domain": "SR 26-2 99% VaR Kupiec 穿透回测 & 14 项模型治理台账",
        "mode": "MULTI_SEAT",
        "seats": ["validator", "compliance", "risk"],
    },
    {
        "domain": "逐标的 symbol_overrides & 数据质量 NMRF / 跳变审计",
        "mode": "MULTI_SEAT",
        "seats": ["quantdev", "validator", "sre"],
    },
    {
        "domain": "CISA 数据血缘延迟 / 运行时非 root 安全 / Append-Only 快照链",
        "mode": "MULTI_SEAT",
        "seats": ["compliance", "sre"],
    },
)


def _sf(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _si(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _pct(val: Any, already_pct: bool = False) -> float | None:
    num = _sf(val)
    if num is None:
        return None
    return round(num if already_pct else num * 100.0, 3)


def normalize_asset_bucket(category: str) -> str:
    return BUCKET_NORMALIZE_MAP.get(str(category or "").upper().strip(), "US_EQUITY")


def normalize_risk_terminal_payload(
    snapshot: dict[str, Any] | None,
    risk_gate: dict[str, Any] | None,
    watchlist: list[dict[str, Any]] | None = None,
    models: list[dict[str, Any]] | None = None,
    security: dict[str, Any] | None = None,
    source: str = "FRM_LIVE_8703",
) -> dict[str, Any]:
    """将上游 FRM V2 各接口或历史归档合并规范化为 GlobalRiskModelV1 结构。"""
    snap = snapshot if isinstance(snapshot, dict) else {}
    gate = risk_gate if isinstance(risk_gate, dict) else {}
    meta_raw = snap.get("meta") if isinstance(snap.get("meta"), dict) else {}
    banner = snap.get("regime_banner") if isinstance(snap.get("regime_banner"), dict) else {}
    contagion = snap.get("contagion") if isinstance(snap.get("contagion"), dict) else {}
    credit = snap.get("credit_liquidity") if isinstance(snap.get("credit_liquidity"), dict) else {}
    portfolio = snap.get("default_portfolio") if isinstance(snap.get("default_portfolio"), dict) else {}
    tail_raw = snap.get("tail_risks") if isinstance(snap.get("tail_risks"), list) else []
    facts_raw = snap.get("stylized_facts") if isinstance(snap.get("stylized_facts"), list) else []
    dq_raw = snap.get("data_quality") if isinstance(snap.get("data_quality"), list) else []

    wl = watchlist if isinstance(watchlist, list) else []
    mdl = models if isinstance(models, list) else []
    sec = security if isinstance(security, dict) else {}

    regime = str(gate.get("regime") or banner.get("regime") or "UNKNOWN").upper()
    stress_score = _sf(gate.get("composite_stress_score"), _sf(banner.get("composite_stress_score"), 0.0)) or 0.0
    slope_5d = _sf(gate.get("stress_slope_5d"), _sf(banner.get("stress_slope_5d"), 0.0)) or 0.0
    trust_status = str(
        gate.get("data_trust_status")
        or banner.get("data_trust_status")
        or meta_raw.get("data_trust_status")
        or "UNINITIALIZED"
    )
    snap_hash = str(gate.get("snapshot_hash") or meta_raw.get("snapshot_hash") or sec.get("snapshot_hash") or "")

    scale_fallback = {"NORMAL": 1.0, "FRAGILE": 0.8, "STRESS": 0.5, "CRISIS": 0.25}.get(regime, 1.0)
    global_scale = _sf(gate.get("global_position_scale"), scale_fallback)
    if global_scale is None:
        global_scale = scale_fallback

    facts_by_sym = {str(f.get("symbol", "")): f for f in facts_raw if isinstance(f, dict)}
    dq_by_sym = {str(d.get("symbol", "")): d for d in dq_raw if isinstance(d, dict)}

    vertices: list[dict[str, Any]] = []
    for tr in tail_raw:
        if not isinstance(tr, dict):
            continue
        sym = str(tr.get("symbol", "")).strip()
        if not sym:
            continue
        f = facts_by_sym.get(sym, {})
        dq = dq_by_sym.get(sym, {})
        cat = str(tr.get("category", "US_EQUITY"))
        vertices.append(
            {
                "symbol": sym,
                "name": str(tr.get("name", sym)),
                "category": cat,
                "asset_bucket": normalize_asset_bucket(cat),
                "liquidity_horizon_days": _si(tr.get("liquidity_horizon_days"), 10),
                "cond_volatility_1d_pct": _pct(tr.get("cond_volatility_1d")),
                "ewma_var_975_pct": _pct(tr.get("ewma_var_975")),
                "ewma_es_pct": _pct(tr.get("ewma_es_975")),
                "garch_evt_var_975_pct": _pct(tr.get("garch_evt_var_975")),
                "garch_evt_es_pct": _pct(tr.get("garch_evt_es_975")),
                "tail_gap_bps": round(_sf(tr.get("tail_gap_bps"), 0.0) or 0.0, 1),
                "es_to_var_ratio": round(_sf(tr.get("es_to_var_ratio"), 0.0) or 0.0, 3),
                "frtb_lh_es_pct": _pct(tr.get("frtb_lh_es_975")),
                "gpd_xi": round(_sf(tr.get("gpd_xi"), 0.0) or 0.0, 3),
                "model_status": str(tr.get("model_status", "ACTIVE")),
                "ann_volatility_pct": _pct(f.get("ann_volatility")),
                "skewness": _sf(f.get("skewness")),
                "excess_kurtosis": _sf(f.get("excess_kurtosis")),
                "hill_tail_index": _sf(f.get("hill_tail_index")),
                "leverage_corr": _sf(f.get("leverage_corr")),
                "abs_return_autocorr_lag1": _sf(f.get("abs_return_autocorr_lag1")),
                "worst_1d_loss_pct": _pct(f.get("worst_1d_loss")),
                "observations": _si(dq.get("observations"), 0),
                "stale_zero_return_days": _si(dq.get("stale_zero_return_days"), 0),
                "nmrf_warning": bool(dq.get("nmrf_warning", False)),
                "glitches_repaired": _si(dq.get("glitches_repaired"), 0),
                "max_drawdown_1d_pct": _pct(dq.get("max_drawdown_1d")),
            }
        )

    spy_es = _sf(banner.get("spy_garch_evt_es_975_pct"))
    vix = _sf(banner.get("vix_level"), _sf(credit.get("vix_current")))
    vix_ratio = _sf(banner.get("vix_term_ratio"), _sf(credit.get("vix_term_ratio")))
    skew = _sf(banner.get("skew_level"), _sf(credit.get("skew_current")))
    move = _sf(banner.get("move_level"), _sf(credit.get("move_current")))
    carry = _sf(banner.get("carry_unwind_score"), _sf(credit.get("carry_unwind_stress_score")))
    abs_pct = _sf(banner.get("absorption_ratio_pct"))
    if abs_pct is None and contagion.get("absorption_ratio_current") is not None:
        raw_abs = _sf(contagion.get("absorption_ratio_current"))
        if raw_abs is not None:
            abs_pct = round(raw_abs * 100.0 if raw_abs <= 1.5 else raw_abs, 2)
    hy_oas = _sf(banner.get("hy_oas_pct"), _sf(credit.get("hy_oas_pct")))
    fed_liq = _sf(banner.get("fed_net_liquidity_bn"), _sf(credit.get("fed_net_liquidity_bn")))

    kpi_8: list[dict[str, Any]] = [
        {
            "key": "spy_garch_evt_es_975_pct",
            "label": "SPY 1D GARCH-EVT ES",
            "value": spy_es,
            "display": f"{spy_es:.2f}%" if spy_es is not None else "--",
            "tone": "red" if (spy_es or 0) >= 6.0 else ("amber" if (spy_es or 0) >= 4.0 else "green"),
            "sub": "97.5% 条件极端尾部预期亏空",
        },
        {
            "key": "vix_term_ratio",
            "label": "VIX / VIX3M 倒挂比",
            "value": vix_ratio,
            "display": f"{vix_ratio:.3f}" + (f" (VIX {vix:.2f})" if vix is not None else "") if vix_ratio is not None else "--",
            "tone": "red" if (vix_ratio or 0) >= 1.0 else ("amber" if (vix_ratio or 0) >= 0.92 else "green"),
            "sub": "≥ 1.0 触发近月恐慌倒挂",
        },
        {
            "key": "skew_level",
            "label": "CBOE SKEW 左尾偏度",
            "value": skew,
            "display": f"{skew:.0f}" if skew is not None else "--",
            "tone": "red" if (skew or 0) >= 150 else ("amber" if (skew or 0) >= 138 else "neutral"),
            "sub": "虚值看跌期权黑天鹅定价",
        },
        {
            "key": "move_level",
            "label": "美债 MOVE 波动率",
            "value": move,
            "display": f"{move:.1f}" if move is not None else "--",
            "tone": "red" if (move or 0) >= 120 else ("amber" if (move or 0) >= 95 else "neutral"),
            "sub": "美债期权隐含利率波动",
        },
        {
            "key": "carry_unwind_score",
            "label": "日元套息平仓压力",
            "value": carry,
            "display": f"{carry:.0f} / 100" if carry is not None else "--",
            "tone": "red" if (carry or 0) >= 65 else ("amber" if (carry or 0) >= 45 else "green"),
            "sub": "美日利差 × FXY 冲击综合分",
        },
        {
            "key": "absorption_ratio_pct",
            "label": "PCA 全球吸收率",
            "value": abs_pct,
            "display": f"{abs_pct:.1f}%" if abs_pct is not None else "--",
            "tone": "red" if (abs_pct or 0) >= 88 else ("amber" if (abs_pct or 0) >= 82 else "neutral"),
            "sub": "系统性跨市场耦合集中度",
        },
        {
            "key": "hy_oas_pct",
            "label": "US HY 高收益债 OAS",
            "value": hy_oas,
            "display": f"{hy_oas:.2f}%" if hy_oas is not None else "--",
            "tone": "red" if (hy_oas or 0) >= 5.5 else ("amber" if (hy_oas or 0) >= 4.2 else "neutral"),
            "sub": "美国高收益信用利差",
        },
        {
            "key": "fed_net_liquidity_bn",
            "label": "美联储美元净流动性",
            "value": fed_liq,
            "display": f"${fed_liq:,.1f}B" if fed_liq is not None else "--",
            "tone": "amber" if (_sf(credit.get("fed_net_liq_4w_change_pct"), 0.0) or 0.0) <= -2.0 else "neutral",
            "sub": "WALCL − TGA − RRP",
        },
    ]

    lineage = sec.get("lineage") or meta_raw.get("lineage") or []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "schema_version": SCHEMA_VERSION,
        "source": source,
        "meta": {
            "snapshot_hash": snap_hash,
            "updated_at": str(meta_raw.get("updated_at") or gate.get("generated_at") or now_iso),
            "start_date": str(meta_raw.get("start_date") or ""),
            "end_date": str(meta_raw.get("end_date") or ""),
            "row_count_prices": _si(meta_raw.get("row_count_prices"), 0),
            "row_count_macro": _si(meta_raw.get("row_count_macro"), 0),
            "data_mode": str(meta_raw.get("data_mode") or "UNKNOWN"),
            "data_trust_status": trust_status,
            "provider_summary": meta_raw.get("provider_summary") or {},
        },
        "shared_core": {
            "schema_version": SCHEMA_VERSION,
            "snapshot_hash": snap_hash,
            "observed_at": str(meta_raw.get("updated_at") or gate.get("generated_at") or now_iso),
            "data_trust_status": trust_status,
            "regime": regime,
            "composite_stress_score": round(stress_score, 2),
            "stress_slope_5d": round(slope_5d, 2),
            "global_position_scale": round(global_scale, 2),
            "trading_halt_recommended": bool(gate.get("trading_halt_recommended", regime == "CRISIS")),
            "halt_reasons": list(gate.get("halt_reasons") or []),
            "headline_summary": str(banner.get("headline_summary") or ""),
            "bucket_risk_gates": list(gate.get("bucket_risk_gates") or []),
            "symbol_overrides": list(gate.get("symbol_overrides") or []),
        },
        "kpi_8": kpi_8,
        "kpi_map": {
            "spy_garch_evt_es_975_pct": spy_es,
            "vix_level": vix,
            "vix_term_ratio": vix_ratio,
            "skew_level": skew,
            "move_level": move,
            "carry_unwind_score": carry,
            "absorption_ratio_pct": abs_pct,
            "hy_oas_pct": hy_oas,
            "fed_net_liquidity_bn": fed_liq,
            "spread_10y_2y_bps": _sf(banner.get("spread_10y_2y_bps"), _sf(credit.get("spread_10y_2y_bps"))),
            "nfci_index": _sf(banner.get("nfci_index")),
        },
        "vertices": vertices,
        "contagion": contagion,
        "credit_liquidity": credit,
        "credit_watchlist": wl,
        "portfolio_sandbox": portfolio,
        "governance": {
            "models_count": len(mdl),
            "models": mdl,
            "security": sec,
            "lineage": lineage,
            "recent_audit_events": sec.get("recent_audit_events") or [],
        },
    }


def rebuild_model_from_db_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    """将 global_risk_model_snapshots 数据库记录无损还原为 GlobalRiskModelV1。"""
    kpi_raw = row.get("kpi_metrics") if isinstance(row.get("kpi_metrics"), dict) else {}
    meta_raw = row.get("governance_meta") if isinstance(row.get("governance_meta"), dict) else {}
    snap = {
        "meta": {
            "snapshot_hash": row.get("snapshot_hash", ""),
            "updated_at": row.get("observed_at") or row.get("observed_cst") or "",
            "data_mode": row.get("data_mode") or "PG_ARCHIVE",
            "data_trust_status": row.get("data_trust_status") or "VERIFIED_LIVE",
            "row_count_prices": meta_raw.get("row_count_prices", 0),
            "row_count_macro": meta_raw.get("row_count_macro", 0),
            "start_date": meta_raw.get("start_date", ""),
            "end_date": meta_raw.get("end_date", ""),
            "lineage": meta_raw.get("lineage", []),
        },
        "regime_banner": {
            "regime": row.get("regime", "UNKNOWN"),
            "composite_stress_score": row.get("composite_stress_score", 0.0),
            "stress_slope_5d": row.get("stress_slope_5d", 0.0),
            "data_trust_status": row.get("data_trust_status", "VERIFIED_LIVE"),
            "headline_summary": kpi_raw.get("headline_summary", ""),
            **kpi_raw,
        },
        "tail_risks": row.get("tail_risks") or [],
        "stylized_facts": row.get("stylized_facts") or [],
        "contagion": row.get("contagion_summary") or {},
        "credit_liquidity": row.get("credit_liquidity") or {},
        "default_portfolio": row.get("portfolio_sandbox") or {},
        "data_quality": meta_raw.get("data_quality") or [],
    }
    gate = {
        "snapshot_hash": row.get("snapshot_hash", ""),
        "generated_at": row.get("observed_at") or row.get("observed_cst") or "",
        "data_trust_status": row.get("data_trust_status", "VERIFIED_LIVE"),
        "regime": row.get("regime", "UNKNOWN"),
        "composite_stress_score": row.get("composite_stress_score", 0.0),
        "stress_slope_5d": row.get("stress_slope_5d", 0.0),
        "global_position_scale": row.get("global_position_scale", 1.0),
        "trading_halt_recommended": bool(row.get("trading_halt_recommended", False)),
        "halt_reasons": row.get("halt_reasons") or [],
        "bucket_risk_gates": row.get("bucket_risk_gates") or [],
        "symbol_overrides": row.get("symbol_overrides") or [],
    }
    return normalize_risk_terminal_payload(
        snapshot=snap,
        risk_gate=gate,
        watchlist=row.get("credit_watchlist") or [],
        models=meta_raw.get("models") or [],
        security=meta_raw.get("security") or {},
        source=f"PG_MODEL_SNAPSHOT_#{row.get('id', '')}",
    )


def build_seat_projection(
    model: dict[str, Any],
    seat_name: str,
    history_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """为指定席位确定性抽取共享底座 + 差异化专属分析切片与实时告警。"""
    sid = seat_name.strip().lower()
    if sid not in SEAT_SPEC_MAP:
        raise KeyError(f"未知席位: {seat_name}")

    spec = SEAT_SPEC_MAP[sid]
    shared = model.get("shared_core") or {}
    vertices = model.get("vertices") or []
    contagion = model.get("contagion") or {}
    credit = model.get("credit_liquidity") or {}
    watchlist = model.get("credit_watchlist") or []
    sandbox = model.get("portfolio_sandbox") or {}
    gov = model.get("governance") or {}
    kpi_map = model.get("kpi_map") or {}
    hmeta = history_meta or {}

    alerts: list[str] = []
    if shared.get("trading_halt_recommended"):
        alerts.append("全局风控总闸已建议停机 (trading_halt_recommended=true)")
    if shared.get("regime") in ("STRESS", "CRISIS"):
        alerts.append(f"当前处于高危风险体制 {shared.get('regime')} ({shared.get('composite_stress_score')}/100)")

    seat_slice: dict[str, Any] = {}

    if sid == "researcher":
        heavy_tails = sorted(
            [v for v in vertices if v.get("excess_kurtosis") is not None],
            key=lambda x: x.get("excess_kurtosis") or 0.0,
            reverse=True,
        )[:6]
        low_hill = sorted(
            [v for v in vertices if v.get("hill_tail_index") is not None],
            key=lambda x: x.get("hill_tail_index") or 99.0,
        )[:6]
        seat_slice = {
            "pit_history_coverage": {
                "total_days": hmeta.get("total_days", model.get("meta", {}).get("row_count_prices", 0)),
                "min_date": hmeta.get("min_date") or model.get("meta", {}).get("start_date"),
                "max_date": hmeta.get("max_date") or model.get("meta", {}).get("end_date"),
                "regime_distribution": {
                    "NORMAL": hmeta.get("normal_days", 0),
                    "FRAGILE": hmeta.get("fragile_days", 0),
                    "STRESS": hmeta.get("stress_days", 0),
                    "CRISIS": hmeta.get("crisis_days", 0),
                },
            },
            "heavy_tail_vertices": [
                {
                    "symbol": v["symbol"],
                    "asset_bucket": v["asset_bucket"],
                    "excess_kurtosis": v["excess_kurtosis"],
                    "skewness": v["skewness"],
                    "hill_tail_index": v["hill_tail_index"],
                    "leverage_corr": v["leverage_corr"],
                }
                for v in heavy_tails
            ],
            "steepest_power_law_vertices": [
                {"symbol": v["symbol"], "hill_tail_index": v["hill_tail_index"], "gpd_xi": v["gpd_xi"]}
                for v in low_hill
            ],
        }
        if any((v.get("hill_tail_index") or 99) < 2.2 for v in low_hill):
            alerts.append("存在 Hill 幂律指数 α < 2.2 的极厚尾顶点，IS 回测需严控杠杆与止损滑点")

    elif sid == "constructor":
        pairs = sorted(
            contagion.get("key_contagion_pairs") or [],
            key=lambda p: _sf(p.get("tail_dep_lambda"), 0.0) or 0.0,
            reverse=True,
        )[:8]
        frtb = sandbox.get("frtb_risk") or {}
        cvar = sandbox.get("cvar_optimization") or {}
        seat_slice = {
            "matrix_denoising": {
                "shrinkage_delta": contagion.get("shrinkage_delta"),
                "sample_condition_number": contagion.get("sample_condition_number"),
                "shrunk_condition_number": contagion.get("shrunk_condition_number"),
                "estimated_t_dof": contagion.get("estimated_t_dof"),
            },
            "systemic_coupling": {
                "absorption_ratio_pct": kpi_map.get("absorption_ratio_pct"),
                "absorption_ratio_zscore": contagion.get("absorption_ratio_zscore"),
            },
            "top_contagion_pairs": pairs,
            "portfolio_diversification": {
                "diversification_benefit_pct": frtb.get("diversification_benefit_pct"),
                "liquidity_multiplier": frtb.get("liquidity_multiplier"),
                "cvar_reduction_pct": cvar.get("cvar_reduction_pct"),
                "optimal_weights": cvar.get("optimal_weights") or {},
            },
        }
        if any((_sf(p.get("tail_dep_lambda"), 0.0) or 0.0) >= 0.35 for p in pairs):
            alerts.append("监测到下尾传染系数 λ_L ≥ 0.35 的高共振资产对，组合需去重控权")

    elif sid == "quantdev":
        long_lh = sorted(
            vertices,
            key=lambda x: (x.get("liquidity_horizon_days") or 0, x.get("frtb_lh_es_pct") or 0.0),
            reverse=True,
        )[:8]
        dq_issues = [
            {
                "symbol": v["symbol"],
                "stale_zero_return_days": v["stale_zero_return_days"],
                "nmrf_warning": v["nmrf_warning"],
                "glitches_repaired": v["glitches_repaired"],
            }
            for v in vertices
            if v.get("nmrf_warning") or (v.get("glitches_repaired") or 0) > 0 or (v.get("stale_zero_return_days") or 0) > 2
        ]
        seat_slice = {
            "symbol_overrides": shared.get("symbol_overrides") or [],
            "frtb_longest_horizon_vertices": [
                {
                    "symbol": v["symbol"],
                    "liquidity_horizon_days": v["liquidity_horizon_days"],
                    "frtb_lh_es_pct": v["frtb_lh_es_pct"],
                    "model_status": v["model_status"],
                }
                for v in long_lh
            ],
            "data_quality_flags": dq_issues,
        }
        if dq_issues:
            alerts.append(f"存在 {len(dq_issues)} 个顶点触发 NMRF/停滞/跳变数据质量标记，工程侧需保留数据清洗护栏")

    elif sid == "macro":
        seat_slice = {
            "liquidity_plumbing": {
                "fed_net_liquidity_bn": credit.get("fed_net_liquidity_bn", kpi_map.get("fed_net_liquidity_bn")),
                "fed_net_liq_4w_change_pct": credit.get("fed_net_liq_4w_change_pct"),
                "fed_cb_swaps_mn": credit.get("fed_cb_swaps_mn"),
                "sofr_effr_spread_bps": credit.get("sofr_effr_spread_bps"),
                "spread_10y_2y_bps": credit.get("spread_10y_2y_bps", kpi_map.get("spread_10y_2y_bps")),
                "spread_10y_3m_bps": credit.get("spread_10y_3m_bps"),
                "btp_bund_spread_bps": credit.get("btp_bund_spread_bps"),
                "us_jp_10y_spread_bps": credit.get("us_jp_10y_spread_bps"),
            },
            "option_forward_signals": {
                "vix": credit.get("vix_current", kpi_map.get("vix_level")),
                "vix3m": credit.get("vix3m_current"),
                "vix_term_ratio": credit.get("vix_term_ratio", kpi_map.get("vix_term_ratio")),
                "skew": credit.get("skew_current", kpi_map.get("skew_level")),
                "move": credit.get("move_current", kpi_map.get("move_level")),
                "ovx": credit.get("ovx_current"),
                "carry_unwind_stress_score": credit.get("carry_unwind_stress_score", kpi_map.get("carry_unwind_score")),
            },
            "global_sovereign_10y": credit.get("global_sovereign_10y") or [],
        }
        if (_sf(credit.get("vix_term_ratio"), 0.0) or 0.0) >= 1.0:
            alerts.append("VIX/VIX3M 期限结构倒挂 (≥1.0)，需升级禁交易窗口")
        if (_sf(credit.get("carry_unwind_stress_score"), 0.0) or 0.0) >= 65.0:
            alerts.append("日元套息平仓压力 ≥65，警惕跨市场流动性抽离")

    elif sid == "validator":
        tail_gap_leaders = sorted(
            vertices,
            key=lambda x: x.get("tail_gap_bps") or 0.0,
            reverse=True,
        )[:8]
        bt = sandbox.get("sr26_2_backtest") or {}
        cvar = sandbox.get("cvar_optimization") or {}
        nmrf_count = sum(1 for v in vertices if v.get("nmrf_warning"))
        seat_slice = {
            "tail_gap_leaders": [
                {
                    "symbol": v["symbol"],
                    "ewma_es_pct": v["ewma_es_pct"],
                    "garch_evt_es_pct": v["garch_evt_es_pct"],
                    "tail_gap_bps": v["tail_gap_bps"],
                    "gpd_xi": v["gpd_xi"],
                }
                for v in tail_gap_leaders
            ],
            "sr26_2_backtest": {
                "window_days": bt.get("window_days"),
                "confidence_level": bt.get("confidence_level"),
                "ewma_breaches": bt.get("ewma_breaches"),
                "ewma_kupiec_pvalue": bt.get("ewma_kupiec_pvalue"),
                "ewma_traffic_light": bt.get("ewma_traffic_light"),
                "garch_evt_breaches": bt.get("garch_evt_breaches"),
                "garch_evt_kupiec_pvalue": bt.get("garch_evt_kupiec_pvalue"),
                "garch_evt_traffic_light": bt.get("garch_evt_traffic_light"),
            },
            "overfitting_and_quality": {
                "raw_sharpe": cvar.get("raw_sharpe"),
                "deflated_sharpe_prob": cvar.get("deflated_sharpe_prob"),
                "nmrf_warning_count": nmrf_count,
            },
        }
        if bt.get("ewma_traffic_light") in ("YELLOW", "RED"):
            alerts.append(f"正态 EWMA VaR 回测亮 {bt.get('ewma_traffic_light')} 灯，盲审必须拒绝纯正态风险假设")

    elif sid == "risk":
        top_es = sorted(vertices, key=lambda x: x.get("garch_evt_es_pct") or 0.0, reverse=True)[:8]
        merton = sorted(
            credit.get("merton_sectors") or [],
            key=lambda m: _sf(m.get("distance_to_default"), 99.0) or 99.0,
        )
        high_credit = sorted(
            [w for w in watchlist if isinstance(w, dict)],
            key=lambda w: _sf(w.get("pd_5y_pct"), -1.0) or -1.0,
            reverse=True,
        )[:6]
        seat_slice = {
            "top_tail_risk_vertices": [
                {
                    "symbol": v["symbol"],
                    "asset_bucket": v["asset_bucket"],
                    "garch_evt_es_pct": v["garch_evt_es_pct"],
                    "frtb_lh_es_pct": v["frtb_lh_es_pct"],
                    "gpd_xi": v["gpd_xi"],
                }
                for v in top_es
            ],
            "merton_weakest_sectors": merton[:6],
            "credit_watchlist_high_risk": [
                {
                    "symbol": w.get("symbol"),
                    "company_name": w.get("company_name"),
                    "implied_rating": w.get("implied_rating"),
                    "pd_5y_pct": w.get("pd_5y_pct"),
                    "synthetic_5y_cds_bps": w.get("synthetic_5y_cds_bps"),
                    "status": w.get("status"),
                }
                for w in high_credit
            ],
            "margin_and_wrong_way": {
                "simm_margin_squeeze_score": credit.get("simm_margin_squeeze_score"),
                "wrong_way_risk_corr_60d": credit.get("wrong_way_risk_corr_60d"),
                "hy_oas_pct": credit.get("hy_oas_pct", kpi_map.get("hy_oas_pct")),
                "eu_hy_oas_pct": credit.get("eu_hy_oas_pct"),
            },
        }
        if any(m.get("warning_level") in ("WATCH", "ALERT", "CRITICAL") for m in merton):
            alerts.append("Merton 结构化板块雷达存在违约距离预警板块")

    elif sid == "pm":
        frtb = sandbox.get("frtb_risk") or {}
        seat_slice = {
            "budget_scaling": {
                "global_position_scale": shared.get("global_position_scale"),
                "bucket_scales": {
                    b.get("bucket"): b.get("bucket_position_scale")
                    for b in (shared.get("bucket_risk_gates") or [])
                    if isinstance(b, dict) and b.get("bucket")
                },
            },
            "portfolio_risk_efficiency": {
                "es_1d_garch_evt_975_pct": _pct(frtb.get("es_1d_garch_evt_975")),
                "es_frtb_lh_adjusted_975_pct": _pct(frtb.get("es_frtb_lh_adjusted_975")),
                "diversification_benefit_pct": frtb.get("diversification_benefit_pct"),
            },
            "symbol_overrides": shared.get("symbol_overrides") or [],
            "regime_transition_count": hmeta.get("regime_transitions", 0),
        }

    elif sid == "compliance":
        sec = gov.get("security") or {}
        seat_slice = {
            "sr26_2_inventory_count": gov.get("models_count", len(gov.get("models") or [])),
            "security_posture": {
                "runtime_uid": sec.get("runtime_uid"),
                "non_root_compliant": sec.get("non_root_compliant"),
                "config_readonly_verified": sec.get("config_readonly_verified"),
                "write_token_enabled": sec.get("write_token_enabled"),
                "quant_service_token_enabled": sec.get("quant_service_token_enabled"),
                "fred_key_configured": sec.get("fred_key_configured"),
                "sec_user_agent_configured": sec.get("sec_user_agent_configured"),
            },
            "recent_audit_events_count": len(gov.get("recent_audit_events") or []),
            "lineage_sources_count": len(gov.get("lineage") or []),
        }
        if sec and sec.get("non_root_compliant") is False:
            alerts.append("合规红线：上游风险引擎未以非 root 身份运行")

    elif sid == "cio-advisor":
        cvar = sandbox.get("cvar_optimization") or {}
        replays = cvar.get("stress_replays") or []
        shocks = cvar.get("hypothetical_outcomes") or []
        seat_slice = {
            "executive_headline": {
                "regime": shared.get("regime"),
                "composite_stress_score": shared.get("composite_stress_score"),
                "stress_slope_5d": shared.get("stress_slope_5d"),
                "global_position_scale": shared.get("global_position_scale"),
                "headline_summary": shared.get("headline_summary"),
            },
            "stress_replays": replays[:5],
            "hypothetical_shocks": shocks[:5],
            "regime_history_mix": {
                "total_days": hmeta.get("total_days", 0),
                "NORMAL": hmeta.get("normal_days", 0),
                "FRAGILE": hmeta.get("fragile_days", 0),
                "STRESS": hmeta.get("stress_days", 0),
                "CRISIS": hmeta.get("crisis_days", 0),
            },
        }

    elif sid == "sre":
        lineage = gov.get("lineage") or []
        degraded = [item for item in lineage if str(item.get("status", "")).upper() not in ("OK", "HEALTHY", "VERIFIED")]
        latencies = [_sf(item.get("latency_ms"), 0.0) or 0.0 for item in lineage]
        seat_slice = {
            "data_trust_status": shared.get("data_trust_status"),
            "source_mode": model.get("source"),
            "lineage_health": {
                "total_sources": len(lineage),
                "degraded_count": len(degraded),
                "max_latency_ms": round(max(latencies), 1) if latencies else 0.0,
                "degraded_sources": [
                    {"source_name": d.get("source_name"), "status": d.get("status"), "detail": d.get("detail")}
                    for d in degraded
                ],
                "sources": lineage,
            },
            "fault_domain_isolation": "上游行情延迟/降级仅缩放预算乘数，绝不单方面触发 MT5 死人开关",
        }
        if degraded:
            alerts.append(f"存在 {len(degraded)} 条外部数据供应链处于非 OK 状态")

    return {
        "schema_version": SCHEMA_VERSION,
        "seat": {
            "seat_id": spec["seat_id"],
            "name_cn": spec["name_cn"],
            "node": spec["node"],
            "port": spec["port"],
            "defense_line": spec["defense_line"],
            "mission": spec["mission"],
            "exclusive_domains": spec["exclusive_domains"],
            "action_outputs": spec["action_outputs"],
        },
        "api_endpoint": f"/api/risk-model/seat/{sid}",
        "shared_core": shared,
        "seat_slice": seat_slice,
        "alerts": alerts,
    }


def build_all_seat_projections(
    model: dict[str, Any],
    history_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建全栈 10 席共享 + 差异化风险数据模型全集与指标覆盖对照矩阵。"""
    seats_map = {
        s["seat_id"]: build_seat_projection(model, s["seat_id"], history_meta=history_meta)
        for s in SEAT_SPECS
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_hash": (model.get("shared_core") or {}).get("snapshot_hash", ""),
        "shared_core_fields": list(SHARED_CORE_FIELDS),
        "coverage_matrix": list(METRIC_COVERAGE_MATRIX),
        "seat_order": [s["seat_id"] for s in SEAT_SPECS],
        "seats": seats_map,
    }


def build_compact_seat_digests(model: dict[str, Any]) -> dict[str, Any]:
    """生成写入只追加快照表 `global_risk_model_snapshots.seat_digests` 的紧凑 10 席存档摘要。"""
    all_proj = build_all_seat_projections(model)
    digests: dict[str, Any] = {}
    for sid, proj in all_proj["seats"].items():
        digests[sid] = {
            "defense_line": proj["seat"]["defense_line"],
            "regime": proj["shared_core"].get("regime"),
            "global_position_scale": proj["shared_core"].get("global_position_scale"),
            "alerts_count": len(proj["alerts"]),
            "alerts": proj["alerts"],
            "exclusive_domains": proj["seat"]["exclusive_domains"],
        }
    return digests


def extract_vertex_history_rows(model: dict[str, Any], ref_date: str = "") -> list[dict[str, Any]]:
    """提取可幂等写入 `global_risk_vertex_history` 的 24 顶点标准化记录。"""
    meta = model.get("meta") or {}
    snap_hash = str(meta.get("snapshot_hash") or (model.get("shared_core") or {}).get("snapshot_hash") or "")
    target_date = (ref_date or str(meta.get("end_date") or "")).strip()
    if not target_date:
        target_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    rows: list[dict[str, Any]] = []
    for v in model.get("vertices") or []:
        rows.append(
            {
                "ref_date": target_date,
                "symbol": v["symbol"],
                "asset_name": v["name"],
                "category": v["category"],
                "asset_bucket": v["asset_bucket"],
                "liquidity_horizon_days": v["liquidity_horizon_days"],
                "cond_volatility_1d": v.get("cond_volatility_1d_pct"),
                "ewma_es_975": v.get("ewma_es_pct"),
                "garch_evt_es_975": v.get("garch_evt_es_pct"),
                "tail_gap_bps": v.get("tail_gap_bps"),
                "frtb_lh_es_975": v.get("frtb_lh_es_pct"),
                "gpd_xi": v.get("gpd_xi"),
                "skewness": v.get("skewness"),
                "excess_kurtosis": v.get("excess_kurtosis"),
                "hill_tail_index": v.get("hill_tail_index"),
                "leverage_corr": v.get("leverage_corr"),
                "model_status": v.get("model_status", "ACTIVE"),
                "snapshot_hash": snap_hash,
            }
        )
    return rows


def diff_model_snapshots(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """比较两次完整风险模型快照 (left -> right) 的核心体制、8 大 KPI、6 桶与 24 顶点变化。"""
    ls = left.get("shared_core") or {}
    rs = right.get("shared_core") or {}

    left_regime = str(ls.get("regime", "UNKNOWN"))
    right_regime = str(rs.get("regime", "UNKNOWN"))
    left_score = _sf(ls.get("composite_stress_score"), 0.0) or 0.0
    right_score = _sf(rs.get("composite_stress_score"), 0.0) or 0.0
    left_scale = _sf(ls.get("global_position_scale"), 1.0) or 1.0
    right_scale = _sf(rs.get("global_position_scale"), 1.0) or 1.0

    lk = left.get("kpi_map") or {}
    rk = right.get("kpi_map") or {}
    kpi_deltas: list[dict[str, Any]] = []
    for item in left.get("kpi_8") or right.get("kpi_8") or []:
        key = item["key"]
        lv = _sf(lk.get(key))
        rv = _sf(rk.get(key))
        delta = round(rv - lv, 4) if (lv is not None and rv is not None) else None
        kpi_deltas.append({"key": key, "label": item["label"], "left": lv, "right": rv, "delta": delta})

    lb_map = {b["bucket"]: b for b in (ls.get("bucket_risk_gates") or []) if isinstance(b, dict) and b.get("bucket")}
    rb_map = {b["bucket"]: b for b in (rs.get("bucket_risk_gates") or []) if isinstance(b, dict) and b.get("bucket")}
    bucket_deltas: list[dict[str, Any]] = []
    for bucket in sorted(set(lb_map.keys()) | set(rb_map.keys())):
        lb = lb_map.get(bucket, {})
        rb = rb_map.get(bucket, {})
        l_sc = _sf(lb.get("bucket_position_scale"))
        r_sc = _sf(rb.get("bucket_position_scale"))
        l_es = _sf(lb.get("avg_es_1d_pct"))
        r_es = _sf(rb.get("avg_es_1d_pct"))
        bucket_deltas.append(
            {
                "bucket": bucket,
                "left_scale": l_sc,
                "right_scale": r_sc,
                "scale_delta": round(r_sc - l_sc, 3) if (l_sc is not None and r_sc is not None) else None,
                "left_avg_es_pct": l_es,
                "right_avg_es_pct": r_es,
                "es_delta_pct": round(r_es - l_es, 3) if (l_es is not None and r_es is not None) else None,
            }
        )

    lv_map = {v["symbol"]: v for v in (left.get("vertices") or []) if isinstance(v, dict) and v.get("symbol")}
    rv_map = {v["symbol"]: v for v in (right.get("vertices") or []) if isinstance(v, dict) and v.get("symbol")}
    vertex_deltas: list[dict[str, Any]] = []
    for sym in set(lv_map.keys()) | set(rv_map.keys()):
        lv = lv_map.get(sym, {})
        rv = rv_map.get(sym, {})
        l_es = _sf(lv.get("garch_evt_es_pct"))
        r_es = _sf(rv.get("garch_evt_es_pct"))
        if l_es is not None and r_es is not None:
            vertex_deltas.append(
                {
                    "symbol": sym,
                    "name": rv.get("name") or lv.get("name") or sym,
                    "left_es_pct": round(l_es, 3),
                    "right_es_pct": round(r_es, 3),
                    "es_delta_pct": round(r_es - l_es, 3),
                    "left_frtb_pct": lv.get("frtb_lh_es_pct"),
                    "right_frtb_pct": rv.get("frtb_lh_es_pct"),
                }
            )
    vertex_deltas.sort(key=lambda x: abs(x["es_delta_pct"]), reverse=True)

    return {
        "left_hash": ls.get("snapshot_hash", ""),
        "right_hash": rs.get("snapshot_hash", ""),
        "left_observed_at": ls.get("observed_at", ""),
        "right_observed_at": rs.get("observed_at", ""),
        "left_regime": left_regime,
        "right_regime": right_regime,
        "regime_changed": left_regime != right_regime,
        "stress_score_delta": round(right_score - left_score, 2),
        "position_scale_delta": round(right_scale - left_scale, 3),
        "kpi_deltas": kpi_deltas,
        "bucket_deltas": bucket_deltas,
        "vertex_es_deltas": vertex_deltas[:12],
    }

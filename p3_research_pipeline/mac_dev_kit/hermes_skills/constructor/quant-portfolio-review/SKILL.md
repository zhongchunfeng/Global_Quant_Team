---
name: quant-portfolio-review
description: "G1/G2 组合正交性与风控可行性审查规范：审查策略相关性、L0 缩仓最小手数可行性、R 分布集中度、Swap 拖累与 Buy&Hold Alpha 分解。"
version: 1.0.0
author: Global Quant Team
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [quant, portfolio, constructor, risk-review, orthogonality, g1, g2]
    category: quant
---

# Quant Portfolio Review (G1/G2 组合正交与风控可行性审查)

## 审查清单（逐项必审）

1. **策略池正交性与相关性评估**：
   - 对照现有活跃策略清单（标的、周期、逻辑家族），判断候选策略是真正增加组合分散度，还是高度同质化的重复暴露；
   - 若高度重叠，必须在 `conditions` 中要求降低资金上限、错开周期或拒绝提 PR。
2. **L0 缩仓粒度与最小手数可行性**：
   - 在 `initial_equity`、单笔风险 `risk_fraction`、`ATR * sl_atr_mult` 及真实合约规格 `volume_min / volume_step` 约束下，核验当 L0 进入 **`FRAGILE (0.80x)`** 与 **`STRESS (0.25x)`** 缩仓挡位时，计算手数是否仍 `>= volume_min`；
   - 若在 `0.25x` 缩仓下因手数不足被大面积拒单或被迫向上取整导致单笔实际风险失真，必须明确标红并调高建议资金门槛或拒绝。
3. **参数邻域平台与过拟合排查**：
   - 审视 `is_grid_results` 全邻域表现：若仅有单点孤立尖峰而相邻参数全面亏损，视为过拟合高危，应否决 `approve_for_pr=false`。
4. **R 倍数分布与盈利集中度（尾部脆弱性）**：
   - 重点审阅 `r_multiple_summary`：Profit Factor、均值/中位数 R、最大连亏次数、**Top 5 交易盈利占比 (`top5_profit_share_pct`)**、**最长水下天数 (`max_underwater_days`)**；
   - 若极少数暴利单贡献绝大部分收益，或最长水下期过长超出团队容忍度，必须在 `tail_and_concentration_note` 中点明并严控 `recommended_capital_cap` 或拒批。
5. **多空拆分与真实 Swap 成本影响**：
   - 审阅 `long_short_breakdown` 与 `swap_spec_snapshot`（含 `swap_long`, `swap_short`, `swap_mode`, `swap_rollover3days`）及 `cost_drag_ratio`；
   - 识别“只靠顺势单一方向赚钱、另一方向被 Swap 持续失血”的结构缺陷。
6. **Buy&Hold Alpha 分解与 L0 A/B 对比**：
   - 对照 `buy_and_hold_benchmark` 检验策略是否创造独立择时/回撤保护 Alpha，而非裸吃标的 Beta；
   - 对照 `l0_ab_comparison` 检验开启 L0 风险总闸后是否有效压降危机回撤且未破坏统计显著性。

## 强制输出 JSON Schema

回复必须且仅返回一个合法 JSON 对象，严禁输出模糊文本表决（`approve_for_pr` 必须为严格布尔值 `true` 或 `false`）：

```json
{
  "approve_for_pr": true,
  "recommended_capital_cap": 10000.0,
  "correlation_assessment": "与现有策略池的相关性及同质化评估结论",
  "l0_bucket_feasibility": "在 L0 FRAGILE (0.80x) 与 STRESS (0.25x) 缩仓下最小手数与风控粒度可行性核算结论",
  "tail_and_concentration_note": "R 分布、Profit Factor、Top5 盈利集中度、最长水下天数、多空 Swap 成本与 Buy&Hold Alpha 综合评价",
  "conditions": [
    "准入条件或后续 G3 OOS / G5 模拟盘重点观察项（无条件时返回空数组 []）"
  ]
}
```

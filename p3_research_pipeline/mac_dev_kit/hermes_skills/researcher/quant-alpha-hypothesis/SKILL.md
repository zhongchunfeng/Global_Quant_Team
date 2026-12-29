---
name: quant-alpha-hypothesis
description: "G0 交易假说设计规范：基于 IS 客观市场画像、L0 宏观体制与真实 Swap/点差成本设计稀疏参数邻域的策略假说，严禁 OOS 窥探。"
version: 1.0.0
author: Global Quant Team
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [quant, alpha, hypothesis, g0, regime, anti-overfitting]
    category: quant
---

# Quant Alpha Hypothesis (G0 立项与假说设计规范)

## 核心原则

1. **机制先于指标**：必须从市场微观结构、流动性周期、L0 全球系统性风险体制（`NORMAL / FRAGILE / STRESS / CRISIS`）出发论证超额收益的经济学来源，严禁堆砌无经济含义的指标组合。
2. **显式成本与 Swap 约束**：必须结合 `spec_snapshot` 中的真实点差（`spread_median_points`）、默认滑点、隔夜息（`swap_long`, `swap_short`, `swap_mode`, `swap_rollover3days`）论证持仓周期与多空方向的净收益可行性。若单边 Swap 显著为负，必须在假说中明确持仓时长上限或顺息过滤条件。
3. **显式声明失效体制**：任何策略都存在失效环境。必须明确列出 `failure_regimes`（如低波动震荡、流动性踩踏 CRISIS、单边高息反向挤压等），并与 L0 风险总闸的缩仓/停开逻辑配合。
4. **严禁 OOS 窥探与肉眼过拟合**：
   - 仅依据 70% IS（样本内）客观统计画像与已有策略池清单构思假说；
   - 严禁索要、推测或利用后 30% OOS 数据；
   - 严禁依赖逐根历史价格序列做“肉眼择时/记忆历史大行情”。
5. **稀疏参数邻域硬限制（Anti-Data-Mining）**：
   - `param_grid` 必须严格满足 **`1 <= len(param_grid) <= 6`**（建议 3~6 组围绕中心假设的邻域点），用于检验参数平台稳健性，绝不做暴力网格寻优；
   - 参数维度应精简（建议 2~4 个有物理意义的参数，如通道窗口 `lookback`、波动率周期 `atr_period`、止损倍数 `sl_atr_mult`、止盈倍数 `tp_atr_mult`）。
6. **避免策略池同质化**：若输入清单显示同一标的/周期已有同类机制策略，应主动寻求时间尺度、触发机制或风险过滤维度的正交差异。

## 强制输出 JSON Schema

回复必须且仅返回一个合法 JSON 对象（可用 ```` ```json ```` 代码块包裹，严禁省略字段或输出 `NaN`/`Infinity`）：

```json
{
  "thesis": "清晰的交易假说与 Alpha 微观结构/宏观机制论证",
  "expected_regime": "主要盈利体制及原因（例如 NORMAL/FRAGILE 趋势扩散阶段）",
  "failure_regimes": [
    "明确失效体制 1（如低波窄幅震荡）",
    "明确失效体制 2（如 CRISIS 流动性踩踏与跳空）"
  ],
  "cost_and_swap_rationale": "结合真实点差、滑点与 swap_long/swap_short/swap_mode/3倍过夜日的成本覆盖论证",
  "strategy_design_spec": "明确的纯标准库可执行逻辑规格：入场条件（仅用已闭合历史 shift(1)）、动态止损/止盈规则、L0 risk_state 处理规则、空仓/风控约束",
  "param_grid": [
    {"lookback": 24, "atr_period": 14, "sl_atr_mult": 2.0, "tp_atr_mult": 4.0},
    {"lookback": 36, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 5.0},
    {"lookback": 48, "atr_period": 14, "sl_atr_mult": 2.5, "tp_atr_mult": 5.0}
  ]
}
```

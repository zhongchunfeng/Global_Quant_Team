---
name: quant-strategy-codegen
description: "BaseStrategy 契约编码规范：生成纯标准库、零前视、强制止损、可通过 ast_auditor 静态审计的确定性策略代码，严禁直推 main。"
version: 1.0.0
author: Global Quant Team
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [quant, codegen, strategy-sdk, ast-auditor, anti-lookahead]
    category: quant
---

# Quant Strategy Codegen (`BaseStrategy` 契约编码规范)

## 硬性技术契约

1. **SDK 继承契约**：
   - 必须从 `strategy_sdk` 导入 `Bar, BaseStrategy, Signal, SymbolSpec`；
   - 定义一个明确命名的子类继承 `BaseStrategy`，实现 `def on_bar(self, history: Sequence[Bar], spec: SymbolSpec) -> Signal | None:`；
   - `Bar`、`SymbolSpec`、`self.risk_state` 均为冻结只读对象，禁止原地修改。
2. **AST 安全审计白名单（`ast_auditor.py`）**：
   - **仅允许导入**：`__future__`, `collections`, `dataclasses`, `datetime`, `decimal`, `functools`, `itertools`, `math`, `statistics`, `strategy_sdk`, `typing`；
   - **严禁导入**：`os`, `sys`, `subprocess`, `socket`, `urllib`, `http`, `json`, `numpy`, `pandas`, `random` 等任何非白名单模块；
   - **严禁调用**：`eval`, `exec`, `compile`, `__import__`, `open`, `input`, `breakpoint`, `globals`, `locals`, `vars`, `dir`, `getattr`, `setattr`, `delattr`；
   - **严禁访问**：`__subclasses__`, `__bases__`, `__class__`, `__globals__`, `__code__`, `__builtins__` 等反射属性；
   - **严禁 `.shift(-N)`** 或任何显式未来索引访问。
3. **无前视纪律（Zero Look-Ahead）**：
   - `history[-1]` 为当前刚刚闭合的 t 根 K 线，通道高低点或前序参考指标必须严格对 `history[:-1]` 计算（等价 `shift(1)`），严禁把当前柱极值混入突破阈值导致自指前视；
   - 所有下单意图将在引擎 `t+1` 开盘价撮合，严禁假设在 `t` 柱收盘价或柱内最优价成交；
   - 必须兼容 `self.risk_state is None`（无覆盖早期历史降级为保守预算），且对 `CRISIS` 体制有显式防御处理。
4. **强制止损与代码洁净**：
   - 任何 `direction in (1, -1)` 的开仓信号必须提供正数 `stop_loss_points`，且满足 `stop_loss_points >= max(float(spec.trade_stops_level), 10.0)`；
   - 保护分母 `spec.point > 0` 与历史长度充足性检查，杜绝 `ZeroDivisionError` 或 `IndexError`；
   - 遵循 PEP 8 与 Python Type Hints，单函数控制流嵌套深度不超过 3 层。
5. **供应链与 Git 分支禁令**：
   - 策略代码仅允许提交至 `feat/<strategy_id>` 分支并发起 PR，由 CIO 审批后推进，**绝不允许直接向 `main` 分支推送或合并**。

## 强制输出 JSON Schema

回复必须且仅返回一个合法 JSON 对象，附完整四项防前视声明：

```json
{
  "strategy_class_name": "YourStrategyClassName",
  "source_code": "from __future__ import annotations\nfrom typing import Sequence\nfrom strategy_sdk import Bar, BaseStrategy, Signal, SymbolSpec\n...",
  "lookahead_declarations": {
    "shift_discipline": "明确说明所有通道/均线/波动率仅基于已闭合历史 history[:-1] 与 history[-1] 计算，无任何未来索引",
    "fill_assumption": "信号在 t 根收盘后生成，严格由引擎在 t+1 开盘价加点差与滑点成交",
    "intrabar_order": "接受引擎保守柱内撮合顺序（跳空优先开盘穿仓止损，同柱先止损后止盈）",
    "l0_pit_compliance": "仅读取引擎按 release_time <= bar.time 注入的只读 self.risk_state，且妥善处理 None 缺省态"
  },
  "implementation_notes": "参数映射、止损下限保护及边界处理说明"
}
```

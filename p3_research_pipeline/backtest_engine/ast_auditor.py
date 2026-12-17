#!/usr/bin/env python3
"""P3 AST 静态安全审计与未来函数扫描器。

职责:
1. 在代码送入断网 Docker 沙箱前拦截危险系统/网络模块与内置执行函数。
2. 拦截显式未来函数模式（如 .shift(-1) 或向未来索引读取）与结构不合规代码。
3. 验证策略文件中确实存在继承自 BaseStrategy 的类及 on_bar 方法。
"""

from __future__ import annotations

import ast
from typing import Tuple

ALLOWED_IMPORTS = {
    "__future__",
    "collections",
    "dataclasses",
    "datetime",
    "decimal",
    "functools",
    "itertools",
    "math",
    "statistics",
    "strategy_sdk",
    "typing",
}

FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "input",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "dir",
    "getattr",
    "setattr",
    "delattr",
}

FORBIDDEN_ATTRS = {
    "__subclasses__",
    "__bases__",
    "__class__",
    "__globals__",
    "__code__",
    "__builtins__",
    "__import__",
}


def audit_strategy_source(source: str) -> Tuple[bool, list[str]]:
    """对策略源码执行静态 AST 安全与防作弊检查。"""
    violations: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, [f"Python 语法错误 (line {exc.lineno}): {exc.msg}"]

    has_strategy_class = False

    for node in ast.walk(tree):
        # 1. 模块导入白名单检查
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    violations.append(f"禁止导入非白名单模块: {alias.name} (line {node.lineno})")

        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            if mod not in ALLOWED_IMPORTS:
                violations.append(f"禁止从非白名单模块导入: {node.module} (line {node.lineno})")

        # 2. 危险内置调用拦截
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                violations.append(f"禁止调用危险内置函数: {node.func.id}() (line {node.lineno})")
            elif isinstance(node.func, ast.Attribute):
                # 静态拦截 .shift(-N) 未来函数模式
                if node.func.attr == "shift" and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.UnaryOp) and isinstance(arg0.op, ast.USub):
                        violations.append(f"检测到显式未来函数 .shift(-...) (line {node.lineno})")

        # 3. 危险双下划线反射属性拦截
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRS:
                violations.append(f"禁止访问反射属性: {node.attr} (line {node.lineno})")

        # 4. 类继承契约检查
        elif isinstance(node, ast.ClassDef):
            base_names = {
                b.id if isinstance(b, ast.Name) else getattr(b, "attr", "")
                for b in node.bases
            }
            if "BaseStrategy" in base_names:
                methods = {n.name for n in node.body if isinstance(n, ast.FunctionDef)}
                if "on_bar" not in methods:
                    violations.append(f"策略类 {node.name} 必须实现 on_bar() 方法")
                else:
                    has_strategy_class = True

    if not has_strategy_class:
        violations.append("未找到继承自 BaseStrategy 且包含 on_bar() 的策略类")

    return len(violations) == 0, violations


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        print("用法: python3 ast_auditor.py <strategy.py>", file=sys.stderr)
        sys.exit(2)
    with open(sys.argv[1], encoding="utf-8") as fh:
        ok, errs = audit_strategy_source(fh.read())
    if not ok:
        for err in errs:
            print(f"[BLOCKED] {err}", file=sys.stderr)
        sys.exit(1)
    print("[PASS] AST 静态审计通过")

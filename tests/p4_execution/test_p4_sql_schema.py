"""Task 2 契约测试：验证 P4 执行层幂等 DDL、CISA 最小特权、初始化脚本与 NUC 同步清单。"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SQL_PATH = REPO_ROOT / "p4_execution_engine" / "01_init_p4_tables.sql"
SH_PATH = REPO_ROOT / "p4_execution_engine" / "01_run_p4_db_init.sh"
SYNC_SH_PATH = REPO_ROOT / "scripts" / "sync_to_nuc.sh"


class TestP4SqlSchema(unittest.TestCase):
    def test_sql_starts_with_connect_and_uses_idempotent_ddl(self) -> None:
        self.assertTrue(SQL_PATH.exists(), f"缺少 SQL 文件: {SQL_PATH}")
        sql = SQL_PATH.read_text(encoding="utf-8")
        self.assertTrue(
            sql.lstrip().startswith("\\connect quant_ops"),
            "01_init_p4_tables.sql 必须以 \\connect quant_ops 开头",
        )
        # 确认所有 CREATE TABLE / CREATE INDEX 均带 IF NOT EXISTS
        create_tables = re.findall(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?\w+", sql, flags=re.IGNORECASE)
        self.assertGreaterEqual(len(create_tables), 3, "应至少创建 3 张 P4 新表")
        for stmt in create_tables:
            self.assertRegex(stmt, r"(?i)CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\b", f"缺少幂等关键字: {stmt}")

        create_indexes = re.findall(r"CREATE\s+INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?\w+", sql, flags=re.IGNORECASE)
        for stmt in create_indexes:
            self.assertRegex(stmt, r"(?i)CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\b", f"索引缺少幂等关键字: {stmt}")

    def test_symbol_registry_adds_swap_rollover3days_idempotently(self) -> None:
        self.assertTrue(SQL_PATH.exists(), f"缺少 SQL 文件: {SQL_PATH}")
        sql = SQL_PATH.read_text(encoding="utf-8")
        self.assertRegex(
            sql,
            r"(?i)ALTER\s+TABLE\s+symbol_registry\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+swap_rollover3days\s+INT\s+NOT\s+NULL\s+DEFAULT\s+3",
        )

    def test_exec_intent_extensions_and_8_status_check(self) -> None:
        self.assertTrue(SQL_PATH.exists(), f"缺少 SQL 文件: {SQL_PATH}")
        sql = SQL_PATH.read_text(encoding="utf-8")
        expected_cols = (
            "magic",
            "symbol",
            "timeframe",
            "bar_time",
            "action",
            "target_direction",
            "target_lots",
            "sl_points",
            "tp_points",
            "expected_price",
            "valid_until",
            "trace_id",
            "l2_check",
            "l1_check",
            "reconciled_at",
            "updated_at",
        )
        for col in expected_cols:
            pattern = rf"(?i)ALTER\s+TABLE\s+exec_intent\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+{col}\b"
            self.assertRegex(sql, pattern, f"exec_intent 缺少幂等扩展列: {col}")

        # 动态清理既有 status CHECK 并重建 exec_intent_status_check
        self.assertRegex(sql, r"(?is)DO\s+\$\$.*?pg_constraint.*?DROP\s+CONSTRAINT\s+IF\s+EXISTS.*?\$\$")
        self.assertIn("ADD CONSTRAINT exec_intent_status_check", sql)
        for status_val in (
            "pending",
            "sent",
            "filled",
            "partial",
            "rejected",
            "expired",
            "reconcile_mismatch",
            "emergency_closed",
        ):
            self.assertIn(f"'{status_val}'", sql, f"exec_intent_status_check 缺少状态: {status_val}")

    def test_new_p4_tables_and_columns(self) -> None:
        self.assertTrue(SQL_PATH.exists(), f"缺少 SQL 文件: {SQL_PATH}")
        sql = SQL_PATH.read_text(encoding="utf-8")
        for tbl in ("execution_deals", "portfolio_risk_state", "reconcile_audit"):
            self.assertRegex(sql, rf"(?i)CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{tbl}\b")

        for col in (
            "deal_ticket",
            "order_ticket",
            "position_ticket",
            "intent_id",
            "strategy_id",
            "magic",
            "symbol",
            "side",
            "entry_type",
            "volume",
            "expected_price",
            "exec_price",
            "slippage_points",
            "commission",
            "swap",
            "profit",
            "deal_time",
            "ingested_at",
        ):
            self.assertRegex(sql, rf"\b{col}\b", f"execution_deals 缺少列: {col}")

        for col in (
            "scope_key",
            "hwm_equity",
            "day_start_equity",
            "day_anchor_date",
            "current_dd_pct",
            "status",
            "reason",
            "updated_at",
        ):
            self.assertRegex(sql, rf"\b{col}\b", f"portfolio_risk_state 缺少列: {col}")
        for risk_status in ("ACTIVE", "WARN", "PAUSED", "FROZEN"):
            self.assertIn(f"'{risk_status}'", sql)

        for col in (
            "reconcile_id",
            "ts",
            "drift_count",
            "naked_sl_count",
            "orphan_count",
            "drift_detail",
            "auto_action",
            "resolved",
        ):
            self.assertRegex(sql, rf"\b{col}\b", f"reconcile_audit 缺少列: {col}")

    def test_cisa_least_privilege_grants_and_revokes(self) -> None:
        self.assertTrue(SQL_PATH.exists(), f"缺少 SQL 文件: {SQL_PATH}")
        sql = SQL_PATH.read_text(encoding="utf-8")

        # execution_deals 严格只追加：仅 SELECT, INSERT，显式 REVOKE UPDATE, DELETE, TRUNCATE
        self.assertRegex(sql, r"(?i)GRANT\s+SELECT,\s*INSERT\s+ON\s+execution_deals\s+TO\s+quant_app")
        self.assertNotRegex(sql, r"(?i)GRANT\s+[^;]*\b(UPDATE|DELETE|TRUNCATE)\b[^;]*ON\s+execution_deals\b")
        self.assertRegex(
            sql,
            r"(?i)REVOKE\s+UPDATE,\s*DELETE,\s*TRUNCATE\s+ON\s+execution_deals\s+FROM\s+quant_app",
        )

        # exec_intent / portfolio_risk_state / reconcile_audit 允许 SELECT, INSERT, UPDATE，显式 REVOKE DELETE, TRUNCATE
        for tbl in ("exec_intent", "portfolio_risk_state", "reconcile_audit"):
            self.assertRegex(
                sql,
                rf"(?i)GRANT\s+SELECT,\s*INSERT,\s*UPDATE\s+ON\s+{tbl}\s+TO\s+quant_app",
            )
            self.assertNotRegex(
                sql,
                rf"(?i)GRANT\s+[^;]*\b(DELETE|TRUNCATE)\b[^;]*ON\s+{tbl}\b",
            )
            self.assertRegex(
                sql,
                rf"(?i)REVOKE\s+DELETE,\s*TRUNCATE\s+ON\s+{tbl}\s+FROM\s+quant_app",
            )

    def test_init_shell_script_security_and_tamper_probe(self) -> None:
        self.assertTrue(SH_PATH.exists(), f"缺少初始化脚本: {SH_PATH}")
        self.assertTrue(os.access(SH_PATH, os.X_OK), f"脚本未赋予可执行权限: {SH_PATH}")
        text = SH_PATH.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", text)
        self.assertIn("EUID", text)
        self.assertIn("01_init_p4_tables.sql", text)
        self.assertIn("quant_app", text)
        self.assertIn("execution_deals", text)
        self.assertIn("insufficient_privilege", text)
        self.assertRegex(text, r"(?i)\bUPDATE\b")
        self.assertRegex(text, r"(?i)\bDELETE\b")

        proc = subprocess.run(["bash", "-n", str(SH_PATH)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"bash -n 失败: {proc.stderr}")

    def test_sync_to_nuc_includes_p4_execution_engine(self) -> None:
        self.assertTrue(SYNC_SH_PATH.exists(), f"缺少同步脚本: {SYNC_SH_PATH}")
        text = SYNC_SH_PATH.read_text(encoding="utf-8")
        self.assertIn('"p4_execution_engine"', text)
        proc = subprocess.run(["bash", "-n", str(SYNC_SH_PATH)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"sync_to_nuc.sh bash -n 失败: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()

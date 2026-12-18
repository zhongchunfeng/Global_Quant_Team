"""Task 1 契约测试：验证 universe_proposals 与 symbol_registry 幂等 DDL 及初始化脚本。"""

from __future__ import annotations

import pathlib
import re
import subprocess
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SQL_PATH = REPO_ROOT / "p3_research_pipeline" / "06_init_universe_selection.sql"
SH_PATH = REPO_ROOT / "p3_research_pipeline" / "06_run_universe_db_init.sh"


class TestUniverseSelectionSchema(unittest.TestCase):
    def test_sql_file_contains_idempotent_symbol_registry_extensions(self) -> None:
        self.assertTrue(SQL_PATH.exists(), f"缺少 SQL 文件: {SQL_PATH}")
        sql = SQL_PATH.read_text(encoding="utf-8")
        self.assertIn("\\connect quant_ops", sql)
        for col in ("swap_long", "swap_short", "swap_mode", "universe_tier", "approved_proposal_id"):
            pattern = rf"ALTER\s+TABLE\s+symbol_registry\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+{col}\b"
            self.assertRegex(sql, pattern, f"缺少幂等扩展列: {col}")

    def test_sql_file_defines_universe_proposals_and_constraints(self) -> None:
        self.assertTrue(SQL_PATH.exists(), f"缺少 SQL 文件: {SQL_PATH}")
        sql = SQL_PATH.read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS universe_proposals", sql)
        for col in (
            "proposal_id",
            "trace_id",
            "action_type",
            "proposed_by",
            "model_id",
            "macro_source_mode",
            "deterministic_metrics",
            "proposed_symbols",
            "approved_symbols",
            "research_rationale",
            "risk_review",
            "status",
            "cio_decision_by",
            "cio_decision_reason",
            "decided_at",
            "created_at",
        ):
            self.assertRegex(sql, rf"\b{col}\b", f"universe_proposals 缺少字段: {col}")

        self.assertIn("('onboard','retire','rebalance_pool')", sql)
        self.assertIn("('hybrid_openbb','mt5_only_fallback')", sql)
        self.assertIn("('pending_risk','pending_cio','approved','partially_approved','rejected','applied')", sql)

    def test_sql_enforces_least_privilege_for_quant_app(self) -> None:
        self.assertTrue(SQL_PATH.exists(), f"缺少 SQL 文件: {SQL_PATH}")
        sql = SQL_PATH.read_text(encoding="utf-8")
        self.assertRegex(sql, r"GRANT\s+SELECT,\s*INSERT,\s*UPDATE\s+ON\s+universe_proposals\s+TO\s+quant_app")
        self.assertNotRegex(sql, r"GRANT\s+[^;]*\b(DELETE|TRUNCATE)\b[^;]*ON\s+universe_proposals")
        self.assertRegex(sql, r"REVOKE\s+DELETE,\s*TRUNCATE\s+ON\s+universe_proposals\s+FROM\s+quant_app")

    def test_init_shell_script_is_strict_and_valid(self) -> None:
        self.assertTrue(SH_PATH.exists(), f"缺少初始化脚本: {SH_PATH}")
        text = SH_PATH.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", text)
        self.assertIn("06_init_universe_selection.sql", text)
        proc = subprocess.run(["bash", "-n", str(SH_PATH)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"bash -n 失败: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()

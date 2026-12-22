"""Task 7 TDD 测试：验证 Hermes 脚本 OAuth 保护、去双品种硬编码与 Web 控制台动态标的读取。"""

from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WEB_APP_DIR = REPO_ROOT / "p3_5_aaia_blackbox" / "web_console" / "app"


class TestDecouplingAndSupplyChain(unittest.TestCase):
    def test_mac_hermes_init_script_protects_google_oauth_and_removes_hardcoded_symbols(self) -> None:
        sh = REPO_ROOT / "p0_setup" / "03_init_mac_hermes_profiles.sh"
        text = sh.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", text)
        self.assertIn("gemini-4-neon", text)
        self.assertIn("symbol_registry", text)
        self.assertIn("Top-Down Risk-First", text)
        self.assertIn("05_switch_mac_hermes_llm.sh", text)
        self.assertNotIn("专注于 XAUUSD-ECN 与 NAS100", text)
        self.assertIn("google-oauth", text.lower())
        proc = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_nuc_hermes_init_script_removes_hardcoded_two_symbol_soul(self) -> None:
        sh = REPO_ROOT / "p0_setup" / "02_init_nuc_hermes_profiles.sh"
        text = sh.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", text)
        self.assertIn("symbol_registry", text)
        self.assertIn("Snapshot #hash", text)
        self.assertIn("NORMAL/FRAGILE/STRESS/CRISIS", text)
        self.assertNotIn("针对 XAUUSD-ECN 与 NAS100 评估", text)
        self.assertNotIn("每日生成 XAUUSD-ECN 与 NAS100 的重大财经事件", text)
        proc = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_web_console_config_shows_gemini_neon_and_db_client_fetches_active_symbols(self) -> None:
        old_path = list(sys.path)
        try:
            sys.path.insert(0, str(WEB_APP_DIR))
            spec_cfg = importlib.util.spec_from_file_location("config", WEB_APP_DIR / "config.py")
            assert spec_cfg and spec_cfg.loader
            cfg_mod = importlib.util.module_from_spec(spec_cfg)
            sys.modules["config"] = cfg_mod
            spec_cfg.loader.exec_module(cfg_mod)

            by_name = {a.name: a for a in cfg_mod.HERMES_AGENTS}
            self.assertIn("gemini-4-neon", by_name["researcher"].model_id)
            self.assertIn("gemini-4-neon", by_name["constructor"].model_id)

            spec_db = importlib.util.spec_from_file_location("test_wc_db", WEB_APP_DIR / "db_client.py")
            assert spec_db and spec_db.loader
            db_mod = importlib.util.module_from_spec(spec_db)
            spec_db.loader.exec_module(db_mod)

            settings = cfg_mod.get_settings()
            with mock.patch.object(db_mod, "run_psql_json", return_value=["XAUUSD-ECN", "EURUSD-ECN", "USOUSD"]):
                syms = db_mod.fetch_active_symbols(settings)
            self.assertEqual(syms, ["XAUUSD-ECN", "EURUSD-ECN", "USOUSD"])

            with mock.patch.object(db_mod, "run_psql_json", side_effect=RuntimeError("db down")):
                fallback = db_mod.fetch_active_symbols(settings)
            self.assertEqual(fallback, ["XAUUSD-ECN", "NAS100."])
        finally:
            sys.modules.pop("config", None)
            sys.path[:] = old_path

    def test_web_console_frontend_does_not_force_hardcoded_two_symbols_on_empty_input(self) -> None:
        app_js = (WEB_APP_DIR / "static" / "app.js").read_text(encoding="utf-8")
        index_html = (WEB_APP_DIR / "static" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn('|| "XAUUSD-ECN,NAS100."', app_js)
        self.assertNotIn('value="XAUUSD-ECN,NAS100."', index_html)
        self.assertNotIn("Mac 算力 (Qwen4-35B-A3B-4bit)", index_html)


if __name__ == "__main__":
    unittest.main()

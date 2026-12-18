"""Task 6 TDD 测试：人类 CIO 标的审批、部分批准、二防否决拦截、12 上限与下架冲突硬阻断。"""

from __future__ import annotations

import importlib.util
import pathlib
import types
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
APPROVE_SCRIPT = REPO_ROOT / "p3_5_aaia_blackbox" / "05_approve_universe_proposal.py"


def _load_approve_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("test_approve_universe_mod", APPROVE_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestApproveUniverseProposal(unittest.TestCase):
    def _sample_proposal(self, veto: bool = False) -> dict[str, object]:
        return {
            "proposal_id": "univ_20261218_231000",
            "trace_id": "trace_univ_20261218_231000",
            "action_type": "onboard",
            "status": "pending_cio",
            "risk_review": {"veto_flag": veto, "output_text": "risk note"},
            "proposed_symbols": [
                {"symbol": "EURUSD-ECN", "action": "onboard", "asset_class": "FX", "spec": {"digits": 5, "point": 0.00001}},
                {"symbol": "USOUSD", "action": "onboard", "asset_class": "ENERGY", "spec": {"digits": 2, "point": 0.01}},
                {"symbol": "USDJPY-ECN", "action": "onboard", "asset_class": "FX", "spec": {"digits": 3, "point": 0.001}},
            ],
        }

    def test_veto_blocks_approval_without_override_flag(self) -> None:
        mod = _load_approve_module()
        prop = self._sample_proposal(veto=True)
        with self.assertRaises(ValueError):
            mod.build_approval_plan(prop, decision="approve", approve_symbols=None, override_veto=False, active_count=2)

        plan = mod.build_approval_plan(prop, decision="approve", approve_symbols=None, override_veto=True, active_count=2)
        self.assertEqual(plan["next_status"], "applied")
        self.assertEqual(len(plan["to_onboard"]), 3)

    def test_partial_approval_marks_partially_approved_and_enforces_research_only(self) -> None:
        mod = _load_approve_module()
        prop = self._sample_proposal(veto=False)
        plan = mod.build_approval_plan(
            prop,
            decision="approve",
            approve_symbols=["EURUSD-ECN", "USOUSD"],
            override_veto=False,
            active_count=2,
        )
        self.assertEqual(plan["next_status"], "partially_approved")
        self.assertEqual([x["symbol"] for x in plan["to_onboard"]], ["EURUSD-ECN", "USOUSD"])
        self.assertEqual(plan["rejected_symbols"], ["USDJPY-ECN"])
        for item in plan["to_onboard"]:
            self.assertEqual(item["target_status"], "research_only")

    def test_pool_capacity_cap_blocks_exceeding_12_symbols(self) -> None:
        mod = _load_approve_module()
        prop = self._sample_proposal(veto=False)
        with self.assertRaises(ValueError):
            mod.build_approval_plan(
                prop,
                decision="approve",
                approve_symbols=["EURUSD-ECN", "USOUSD"],
                override_veto=False,
                active_count=11,
                max_active_symbols=12,
            )

    def test_retire_conflict_hard_blocks_active_g4_g6_or_running_queue(self) -> None:
        mod = _load_approve_module()
        active_strats = [
            {"strategy_id": "s1", "stage": "G5", "symbols": ["XAUUSD-ECN"]},
            {"strategy_id": "s2", "stage": "G2", "symbols": ["EURUSD-ECN"]},
        ]
        pending_jobs = [
            {"job_id": "j1", "status": "running", "symbol": "NAS100."},
        ]
        conflicts = mod.validate_retire_conflicts(
            symbols_to_retire=["XAUUSD-ECN", "NAS100."],
            active_strategies=active_strats,
            pending_jobs=pending_jobs,
            force_retire=False,
        )
        self.assertEqual(len(conflicts), 2)
        self.assertTrue(any("XAUUSD-ECN" in c and "G5" in c for c in conflicts))
        self.assertTrue(any("NAS100." in c and "running" in c for c in conflicts))

        # force_retire=True 放行并返回空阻断列表
        forced = mod.validate_retire_conflicts(
            symbols_to_retire=["XAUUSD-ECN", "NAS100."],
            active_strategies=active_strats,
            pending_jobs=pending_jobs,
            force_retire=True,
        )
        self.assertEqual(forced, [])

    def test_blocks_reapproving_finalized_proposal_and_re_enables_disabled_symbol_sql(self) -> None:
        mod = _load_approve_module()
        done_prop = self._sample_proposal(veto=False)
        done_prop["status"] = "applied"
        with self.assertRaises(ValueError):
            mod.build_approval_plan(done_prop, decision="approve", approve_symbols=None, override_veto=False, active_count=2)

        # 验证 SQL 生成：含事务锁、重上架重置 disabled->research_only、零值 digits=0 不被覆盖为 2
        src = APPROVE_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("pg_advisory_xact_lock", src)
        self.assertIn("WHEN symbol_registry.status = 'disabled' THEN 'research_only'", src)
        self.assertIn("AND status IN ('pending_risk', 'pending_cio')", src)
        self.assertEqual(mod._opt_int({"digits": 0}, "digits", 2), 0)

    def test_retire_conflict_matches_job_strategy_symbols_and_avoids_prefix_false_positive(self) -> None:
        mod = _load_approve_module()
        jobs = [
            {"job_id": "j_link", "status": "queued", "strategy_symbols": ["XAUUSD-ECN"], "payload": {"task": "optimize"}},
            {"job_id": "j_other", "status": "queued", "strategy_symbols": ["US300"], "payload": {"task": "test US300"}},
        ]
        c1 = mod.validate_retire_conflicts(["XAUUSD-ECN"], [], jobs, force_retire=False)
        self.assertEqual(len(c1), 1)
        c2 = mod.validate_retire_conflicts(["US30"], [], jobs, force_retire=False)
        self.assertEqual(c2, [], "短代码 US30 不应被 US300 误伤")


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""v0.7 负证据账本（negatives.jsonl）与防隧道视野门禁测试。"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ai-service", "evoguard"))

import core                                                 # noqa: E402
import negative_ledger as NL                                # noqa: E402
import skills as SK                                         # noqa: E402


class TestNegativeEvidenceLedger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = os.path.join(self.tmp.name, "negatives.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_unseen_pair_is_never_skipped(self):
        d = NL.should_skip(self.ledger, task_sig="order|timeout|single",
                           skill_hash="abc123", mode="standard")
        self.assertFalse(d["skip"])
        self.assertEqual(d["reason"], "unseen_pair")
        self.assertEqual(d["failures"], 0)

    def test_repeated_failures_trigger_visible_skip_in_standard_mode(self):
        NL.record_negative(self.ledger, task_sig="order|timeout|single",
                           skill_hash="abc123", verdict="REJECT", gain_pp=0.0)
        d1 = NL.should_skip(self.ledger, task_sig="order|timeout|single",
                            skill_hash="abc123", mode="standard", min_failures=2)
        self.assertFalse(d1["skip"])
        self.assertEqual(d1["reason"], "insufficient_negative_evidence")
        self.assertEqual(d1["failures"], 1)

        NL.record_negative(self.ledger, task_sig="order|timeout|single",
                           skill_hash="abc123", verdict="REJECT", gain_pp=-5.0)
        d2 = NL.should_skip(self.ledger, task_sig="order|timeout|single",
                            skill_hash="abc123", mode="standard", min_failures=2)
        self.assertTrue(d2["skip"])
        self.assertEqual(d2["reason"], "repeated_negative_evidence")
        self.assertEqual(d2["failures"], 2)
        self.assertEqual(d2["last_verdict"], "REJECT")

    def test_strict_and_paranoid_modes_ignore_negative_ledger(self):
        for _ in range(4):
            NL.record_negative(self.ledger, task_sig="kb|retrieval|single",
                               skill_hash="dead01", verdict="REJECT")
        for mode in ("strict", "paranoid"):
            d = NL.should_skip(self.ledger, task_sig="kb|retrieval|single",
                               skill_hash="dead01", mode=mode, min_failures=2)
            self.assertFalse(d["skip"], "mode=%s must never skip" % mode)
            self.assertEqual(d["reason"], "strict_mode_ignores_ledger")

    def test_corrupted_jsonl_lines_do_not_crash(self):
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.write("{broken json\n")
            f.write("\n")
        NL.record_negative(self.ledger, task_sig="a|b|single",
                           skill_hash="h1", verdict="REJECT")
        s = NL.summary(self.ledger)
        self.assertEqual(s["entries"], 1)
        self.assertEqual(s["unique_dead_ends"], 1)

    def test_size_rotation_caps_file_growth(self):
        for i in range(10):
            NL.record_negative(self.ledger, task_sig="a|b|single",
                               skill_hash="h%d" % i, verdict="REJECT",
                               reason="x" * 100, max_bytes=300)
        self.assertTrue(os.path.isfile(self.ledger + ".1"))

    def test_skills_evaluate_reject_auto_records_to_ledger(self):
        db = os.path.join(self.tmp.name, "evo.db")
        store = core.Store(db)
        SK.ensure_schema(store)
        sk = {
            "id": "sk_dead_01", "name": "bad_retry",
            "task_type": "order", "fault_type": "timeout",
            "strategy": "retry_once", "required_tools": [],
            "safety": "read_only", "status": SK.CANDIDATE,
            "version": 1, "scope": SK.SINGLE, "created_at": 1.0,
        }
        SK.save(store, sk)
        cases = [{"agent_type": "order", "task_id": "t%d" % i,
                  "fault_type": "timeout"} for i in range(3)]
        guards = [{"agent_type": "order", "task_id": "g%d" % i,
                   "fault_type": None} for i in range(3)]
        # guard 全过，但 target 上 baseline 和 candidate 全失败 -> gain=0 -> REJECT
        def _runner(case, _sk):
            return case["task_id"].startswith("g")
        for _ in range(2):
            ev = SK.evaluate(store, sk, cases, guards, _runner)
            self.assertEqual(ev["verdict"], "REJECT")
        lp = SK.default_negative_ledger_path(store)
        self.assertTrue(os.path.isfile(lp))
        d_std = SK.check_negative_skip(store, sk, mode="standard", min_failures=2)
        d_strict = SK.check_negative_skip(store, sk, mode="strict", min_failures=2)
        self.assertTrue(d_std["skip"])
        self.assertEqual(d_std["failures"], 2)
        self.assertFalse(d_strict["skip"])


if __name__ == "__main__":
    unittest.main()

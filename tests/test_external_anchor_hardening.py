# -*- coding: utf-8 -*-
"""库外审计锚点并发写入序列化与整文件单调性/篡改校验测试。"""
import json
import os
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ai-service", "evoguard"))

import external_anchor as EA                                # noqa: E402


class TestExternalAnchorHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "anchor.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_concurrent_append_event_keeps_strictly_monotonic_seq(self):
        sink = EA.ExternalAnchorSink(self.path, key="anchor-secret")
        errs = []

        def worker(idx):
            try:
                for j in range(5):
                    sink.append_event("auto_rollback", {"w": idx, "j": j})
            except Exception as exc:                        # noqa: BLE001
                errs.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errs, [])
        rep = EA.verify_anchor_file(self.path, key="anchor-secret")
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["total"], 20)
        self.assertEqual(rep["verified"], 20)
        self.assertTrue(rep["seq_monotonic"])
        self.assertTrue(rep["hmac_checked"])

    def test_verify_anchor_file_detects_tamper_corrupted_line_and_seq_rollback(self):
        sink = EA.ExternalAnchorSink(self.path, key="k1")
        sink.append(seq=1, tail_hash="aaa")
        sink.append(seq=2, tail_hash="bbb")
        self.assertTrue(EA.verify_anchor_file(self.path, key="k1")["ok"])

        # 1) 注入 seq 回退行
        sink.append(seq=2, tail_hash="ccc")
        rep = EA.verify_anchor_file(self.path, key="k1")
        self.assertFalse(rep["ok"])
        self.assertFalse(rep["seq_monotonic"])

        # 2) 注入坏 JSON 行
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("{broken\n")
        rep2 = EA.verify_anchor_file(self.path, key="k1")
        self.assertFalse(rep2["ok"])
        self.assertEqual(rep2["corrupted"], 1)

    def test_nan_ts_rejected(self):
        rec = {"seq": 1, "tail_hash": "abc", "ts": float("nan"), "hmac": ""}
        self.assertFalse(EA.verify_anchor(rec))


if __name__ == "__main__":
    unittest.main()

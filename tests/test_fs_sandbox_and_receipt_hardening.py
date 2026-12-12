# -*- coding: utf-8 -*-
"""文件沙箱路径规范化加固 + Action Receipt 算法校验与防重放过期测试。"""
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ai-service", "evoguard"))

import fs_sandbox as FS                                     # noqa: E402
import receipt as RC                                        # noqa: E402


class TestFsSandboxHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sb = FS.SandboxExecutor(self.tmp.name, allow_write=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_windows_reserved_device_names_rejected(self):
        for bad in ("CON.py", "nul.txt", "sub/AUX.json", "COM1.log", "LPT9.md"):
            with self.assertRaises(FS.SandboxError, msg=bad) as ctx:
                self.sb.resolve(bad, for_write=True)
            self.assertIn("reserved_device_name_rejected", str(ctx.exception))

    def test_control_chars_rejected(self):
        for bad in ("notes\nfake.txt", "notes\rfake.txt", "a\x1fb.txt", "a\x7fb.txt"):
            with self.assertRaises(FS.SandboxError, msg=repr(bad)):
                self.sb.resolve(bad, for_write=True)

    def test_normal_nested_file_still_allowed(self):
        rel, _ = self.sb.resolve("sub/config.json", for_write=True)
        self.assertEqual(rel, "sub/config.json")


class TestReceiptHardening(unittest.TestCase):
    def test_unsupported_sig_alg_rejected(self):
        rec = RC.sign({"decision": "allow"}, key="k1", boundary="mcp")
        rec["sig_alg"] = "none"
        v = RC.verify(rec, key="k1")
        self.assertFalse(v["valid"])
        self.assertEqual(v["reason"], "unsupported_sig_alg")

    def test_expired_receipt_rejected_when_max_age_set(self):
        rec = RC.sign({"decision": "deny"}, key="k1", boundary="mcp")
        future_now = rec["ts"] + 600.0
        v_exp = RC.verify(rec, key="k1", max_age_s=300, now=future_now)
        self.assertFalse(v_exp["valid"])
        self.assertEqual(v_exp["status"], "expired")
        v_ok = RC.verify(rec, key="k1", max_age_s=300, now=rec["ts"] + 10.0)
        self.assertTrue(v_ok["valid"])


if __name__ == "__main__":
    unittest.main()

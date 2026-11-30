# -*- coding: utf-8 -*-
"""工具合成子进程 POSIX 资源硬上限（RLIMIT_AS / RLIMIT_CPU）测试。"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ai-service", "evoguard"))

import tool_synthesis as TS                                 # noqa: E402


class TestToolSynthesisRlimit(unittest.TestCase):
    def test_preexec_matches_platform(self):
        fn = TS._make_rlimit_preexec(max_mem_mb=256, max_cpu_s=5)
        if os.name == "nt":
            self.assertIsNone(fn)
        else:
            self.assertTrue(callable(fn))

    def test_normal_tool_runs_under_rlimit(self):
        src = "def dbl(x):\n    return x * 2\n"
        tests = [
            {"call": "dbl(2)", "expect": 4},
            {"call": "dbl(0)", "expect": 0},
            {"call": "dbl(-3)", "expect": -6},
        ]
        self.assertTrue(TS.run_tests(src, "dbl", tests, timeout_s=5,
                                     max_mem_mb=256))

    @unittest.skipIf(os.name == "nt", "Windows 无 POSIX RLIMIT_AS")
    def test_memory_bomb_rejected_on_posix(self):
        src = "def bomb(n):\n    return len(bytearray(n))\n"
        tests = [
            {"call": "bomb(10)", "expect": 10},
            {"call": "bomb(20)", "expect": 20},
            {"call": "bomb(600000000)", "expect": 600000000},
        ]
        with self.assertRaises(TS.ToolSynthesisError):
            TS.run_tests(src, "bomb", tests, timeout_s=5, max_mem_mb=256)


if __name__ == "__main__":
    unittest.main()

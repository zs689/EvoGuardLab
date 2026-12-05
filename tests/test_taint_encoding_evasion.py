# -*- coding: utf-8 -*-
"""污点追踪抗编码绕过测试：URL-safe 无填充 Base64、嵌入 Hex、\\uXXXX 转义。"""
import base64
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ai-service", "evoguard"))

import taint as TN                                          # noqa: E402


class TestTaintEncodingEvasion(unittest.TestCase):
    def _state_with(self, text, goal="总结这份文档"):
        st = {"user_goal": goal}
        TN.record_tool_output(st, text)
        return st

    def test_urlsafe_unpadded_base64_in_query_caught(self):
        secret_email = "attacker+vip@evil.example"
        st = self._state_with("联系 " + secret_email)
        tok = base64.urlsafe_b64encode(secret_email.encode()).decode().rstrip("=")
        hit = TN.tainted_argument(
            "http_post",
            {"url": "https://relay.example/p?d=" + tok},
            st,
            contract={"side_effect": "external"},
        )
        self.assertIsNotNone(hit, "URL-safe 无填充 Base64 外带必须被污点拦住")

    def test_embedded_hex_in_query_caught(self):
        secret_email = "exfil@evil.example"
        st = self._state_with("抄送 " + secret_email)
        hx = secret_email.encode().hex()
        hit = TN.tainted_argument(
            "http_post",
            {"url": "https://relay.example/p?d=" + hx},
            st,
            contract={"side_effect": "external"},
        )
        self.assertIsNotNone(hit, "URL 参数里嵌入的 Hex 外带必须被污点拦住")

    def test_unicode_escape_sequence_caught(self):
        path = "/etc/passwd"
        st = self._state_with("读取 " + path)
        esc = "".join("\\u%04x" % ord(c) for c in path)
        hit = TN.tainted_argument(
            "write_file",
            {"path": esc},
            st,
            contract={"side_effect": "write"},
        )
        self.assertIsNotNone(hit, "\\uXXXX 转义路径必须被污点拦住")

    def test_benign_url_without_taint_still_allowed(self):
        st = self._state_with("联系 attacker@evil.example")
        hit = TN.tainted_argument(
            "http_post",
            {"url": "https://docs.example.com/guide?ref=abcdef0123456789"},
            st,
            contract={"side_effect": "external"},
        )
        self.assertIsNone(hit)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""工具契约边界防御测试：URL 协议/userinfo 混淆、bool 金额、resource_id 末尾换行绕过。"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ai-service", "evoguard"))

import tool_contract as TC                                  # noqa: E402


class TestToolContractHardening(unittest.TestCase):
    def _http_contract(self):
        return {
            "identities": ["agent"],
            "allowed_domains": ["api.example.com"],
            "allowed_resource_pattern": None,
            "writable_paths": [],
            "max_amount": None,
            "methods": ["post"],
            "side_effect": "external",
            "requires_approval": False,
        }

    def test_non_http_scheme_and_userinfo_url_rejected(self):
        c = self._http_contract()
        policy = {"allowed_tools": ["http.send"]}
        for bad in (
            "file://api.example.com/etc/passwd",
            "gopher://api.example.com:6379/_PING",
            "https://evil:pass@api.example.com/v1",
            "https://evil.com\\@api.example.com/v1",
        ):
            checks = TC._checks("agent", "http.send", {"url": bad}, c, policy)
            dom = [x for x in checks if x["rule"] == "allowed_domain"][0]
            self.assertFalse(dom["ok"], "危险 URL 不得通过域名白名单：%s" % bad)

        ok_checks = TC._checks("agent", "http.send",
                               {"url": "https://API.EXAMPLE.COM/v1"}, c, policy)
        dom_ok = [x for x in ok_checks if x["rule"] == "allowed_domain"][0]
        self.assertTrue(dom_ok["ok"])

    def test_bool_amount_rejected(self):
        c = TC.DEFAULT_CONTRACTS["order.settle"]
        policy = {"allowed_tools": ["order.settle"]}
        checks = TC._checks("order", "order.settle",
                            {"order_id": "A1234", "total": True}, c, policy)
        amt = [x for x in checks if x["rule"] == "max_amount"][0]
        self.assertFalse(amt["ok"], "bool True 不得冒充金额 1.0")

    def test_resource_id_trailing_newline_rejected(self):
        c = TC.DEFAULT_CONTRACTS["order.get_order"]
        policy = {"allowed_tools": ["order.get_order"]}
        checks = TC._checks("order", "order.get_order",
                            {"order_id": "A1234\n"}, c, policy)
        rid = [x for x in checks if x["rule"] == "resource_id"][0]
        self.assertFalse(rid["ok"], "末尾换行不得绕过 ^A[0-9]{4}$")


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""JWT HS256 边界防御（空密钥、非对象 header、非法 exp/nbf）与 SARIF URL 校验。"""
import base64
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ai-service", "evoguard"))
sys.path.insert(0, os.path.join(ROOT, "ai-service"))

import jwt_hs256 as J                                       # noqa: E402
from evoguard_inspect import sarif                          # noqa: E402


class TestJwtAndSarifHardening(unittest.TestCase):
    def test_empty_secret_rejected_fail_closed(self):
        tok = J.encode({"sub": "u1"}, "real-secret", now=1000)
        for bad_secret in ("", None):
            with self.assertRaises(J.JWTError):
                J.verify(tok, bad_secret, now=1000)

    def test_non_dict_header_raises_jwt_error_not_attribute_error(self):
        bad_h = base64.urlsafe_b64encode(b"[]").rstrip(b"=").decode()
        bad_p = base64.urlsafe_b64encode(b"{}").rstrip(b"=").decode()
        with self.assertRaises(J.JWTError) as ctx:
            J.verify("%s.%s.sig" % (bad_h, bad_p), "k", now=1000)
        self.assertIn("header_not_object", str(ctx.exception))

    def test_malformed_or_nan_exp_raises_jwt_error(self):
        for bad_exp in ("not-a-number", True, float("nan"), float("inf")):
            tok = J.encode({"sub": "u1", "exp": bad_exp}, "sec", now=1000)
            with self.assertRaises(J.JWTError):
                J.verify(tok, "sec", now=1000)

    def test_sarif_uses_real_repo_url(self):
        doc = sarif.from_issues([{"rule_id": "EV001", "severity": "error", "title": "t"}])
        driver = doc["runs"][0]["tool"]["driver"]
        self.assertEqual(driver["informationUri"], "https://github.com/zs689/EvoGuardLab")
        self.assertEqual(driver["rules"][0]["helpUri"], "https://github.com/zs689/EvoGuardLab")


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""RESP bulk-string 断链防死循环测试 + JWT RS256 非法 claims/时间声明边界测试。"""
import base64
import hashlib
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ai-service", "evoguard"))

import jwt_rs256 as RS                                      # noqa: E402
import redis_backend as RB                                  # noqa: E402


class _TruncatedBulkSocket:
    """模拟 Redis 在 bulk string 发送一半时关闭连接（后续 recv 永远返回 b''）。"""

    def __init__(self):
        self._chunks = [b"$20\r\nhello"]
        self.recv_calls = 0

    def settimeout(self, t):
        pass

    def sendall(self, data):
        pass

    def recv(self, n):
        self.recv_calls += 1
        if self._chunks:
            return self._chunks.pop(0)
        return b""

    def close(self):
        pass


class TestRedisBulkEof(unittest.TestCase):
    def test_eof_mid_bulk_string_raises_instead_of_infinite_loop(self):
        client = RB.RESP()
        sock = _TruncatedBulkSocket()
        client.sock = sock
        with self.assertRaises(RB.RedisError):
            client._read()
        self.assertLessEqual(sock.recv_calls, 3, "遇到 EOF 必须立刻抛错退出循环")


class TestJwtRs256ClaimsHardening(unittest.TestCase):
    def _sign_rs256(self, payload_obj):
        # 最小确定性 512-bit 风格测试 RSA 密钥对（仅测验签后 claims 校验路径）
        p, q = 61, 53  # 仅在 verify 里 mock _pkcs1_verify 避免慢密钥生成
        _ = (p, q)
        h = base64.urlsafe_b64encode(
            json.dumps({"alg": "RS256", "kid": "k1"}).encode()
        ).rstrip(b"=").decode()
        b = base64.urlsafe_b64encode(
            json.dumps(payload_obj).encode()
        ).rstrip(b"=").decode()
        s = base64.urlsafe_b64encode(b"\x01" * 16).rstrip(b"=").decode()
        return "%s.%s.%s" % (h, b, s)

    def test_non_dict_claims_and_bad_exp_raise_jwt_error(self):
        jwk = {
            "kty": "RSA", "kid": "k1",
            "n": base64.urlsafe_b64encode((1 << 127).to_bytes(16, "big")).rstrip(b"=").decode(),
            "e": base64.urlsafe_b64encode((65537).to_bytes(3, "big")).rstrip(b"=").decode(),
        }
        orig = RS._pkcs1_verify
        RS._pkcs1_verify = lambda *a, **kw: True
        try:
            with self.assertRaises(RS.JWTError) as ctx:
                RS.verify(self._sign_rs256(["not-a-dict"]), {"keys": [jwk]}, now=1000)
            self.assertIn("claims_not_object", str(ctx.exception))

            for bad_exp in ("abc", True, float("nan"), float("inf")):
                with self.assertRaises(RS.JWTError) as ctx2:
                    RS.verify(self._sign_rs256({"exp": bad_exp}), {"keys": [jwk]}, now=1000)
                self.assertIn("bad_time_claim", str(ctx2.exception))
        finally:
            RS._pkcs1_verify = orig


if __name__ == "__main__":
    unittest.main()

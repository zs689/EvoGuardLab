"""Exercise service boundaries without an external identity provider."""
import io
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "ai-service" / "evoguard"))

import live_client
import tool_synthesis
import light_classifier
from evidence_gate.docx_reader import read_docx
from infrastructure.jwt_auth import build_verifier

try:
    import jwt
except ImportError:
    jwt = None


class ServiceBoundaries(unittest.TestCase):
    def test_enterprise_disables_python_tools_before_loading(self):
        for name in ("AGENTLAB_MODE", "EVOGUARD_MODE"):
            with patch.dict(os.environ, {name: "enterprise"}):
                with self.assertRaisesRegex(tool_synthesis.ToolSynthesisError, "demo"):
                    tool_synthesis.synthesize_tool("f", "", [])
                with self.assertRaisesRegex(tool_synthesis.ToolSynthesisError, "demo"):
                    tool_synthesis.reload_synthesized(None, None)
                with self.assertRaisesRegex(tool_synthesis.ToolSynthesisError, "demo"):
                    tool_synthesis.run_tests("", "f", [])

    def test_model_override_has_no_silent_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"EVOGUARD_LIGHT_WEIGHTS": tmp}):
                with self.assertRaises(FileNotFoundError):
                    light_classifier.load()

    def test_docx_rejects_missing_body_and_oversize_before_parsing(self):
        for data in (b"<document/>", b" " * (16 * 1024 * 1024 + 1)):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("word/document.xml", data)
            with self.assertRaises(ValueError):
                read_docx(buf)


@unittest.skipUnless(jwt, "install the enterprise extra")
class EnterpriseAuth(unittest.TestCase):
    env = {"EVOGUARD_JWT_AUDIENCE": "api", "EVOGUARD_JWT_ISSUER": "issuer",
           "EVOGUARD_JWT_SECRET": "x" * 32, "EVOGUARD_AUTH_MODE": "jwt_hs256"}

    def token(self, **extra):
        claims = dict(iss="issuer", aud="api", exp=int(time.time()) + 180,
                      sub="alice", tenant_id="acme", roles=["reader"])
        claims.update(extra)
        return jwt.encode(claims, self.env["EVOGUARD_JWT_SECRET"], algorithm="HS256")

    def test_claims_and_configuration(self):
        verify = build_verifier("jwt_hs256", self.env)
        self.assertEqual(verify(self.token())["actor"], "alice")
        for invalid in (dict(roles="admin"), dict(tenant_id=".."), dict(exp=0),
                        dict(iss="unknown"), dict(aud="other")):
            with self.assertRaises((ValueError, jwt.InvalidTokenError)):
                verify(self.token(**invalid))
        with self.assertRaises(ValueError):
            build_verifier("jwt_hs256", dict(self.env, EVOGUARD_JWT_SECRET="short"))

    def test_rs256_uses_configured_key_and_rejects_wrong_algorithm(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from types import SimpleNamespace
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        env = dict(self.env, EVOGUARD_OIDC_ISSUER="issuer",
                   EVOGUARD_JWKS_URL="https://issuer.example/jwks")
        with patch.object(jwt, "PyJWKClient") as client:
            verify = build_verifier("jwt_rs256", env)
            client.return_value.get_signing_key_from_jwt.return_value = SimpleNamespace(
                key=private.public_key())
            claims = dict(iss="issuer", aud="api", exp=int(time.time()) + 60,
                          sub="alice", tenant_id="acme")
            token = jwt.encode(claims, private, algorithm="RS256")
            self.assertEqual(verify(token)["tenant"], "acme")
            with self.assertRaises(jwt.InvalidTokenError):
                verify(self.token())

    def test_http_jwt_never_falls_back_to_static_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(self.env, AGENTLAB_MODE="enterprise", AGENTLAB_DATA_ROOT=tmp,
                       AGENTLAB_DB=os.path.join(tmp, "app.db"),
                       AGENTLAB_AUDIT_DB=os.path.join(tmp, "audit.db"),
                       AGENTLAB_APPROVAL_BACKEND="stub-review-queue",
                       AGENTLAB_IDENTITY_MAP='{"static":{"tenant":"other"}}')
            with live_client.Service(env) as svc:
                for auth, expected in (("Bearer static", 401), ("Basic " + self.token(), 401),
                                       ("Bearer " + self.token(), 200)):
                    status, _, _ = live_client.http(svc.port, "GET", "/api/live",
                                                    {"Authorization": auth})
                    self.assertEqual(status, expected, svc.tail())

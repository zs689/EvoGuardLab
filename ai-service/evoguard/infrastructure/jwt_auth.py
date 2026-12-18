"""Enterprise identity verification. Offline demos do not need PyJWT."""
import math
import re
from urllib.parse import urlsplit


def build_verifier(mode, env):
    import jwt

    audience = env["EVOGUARD_JWT_AUDIENCE"].strip()
    if mode == "jwt_hs256":
        issuer = env["EVOGUARD_JWT_ISSUER"].strip()
        algorithm = "HS256"
        secret = env["EVOGUARD_JWT_SECRET"].encode()
        if len(secret) < 32:
            raise ValueError("HS256 requires at least 32 bytes")
    elif mode == "jwt_rs256":
        issuer = env["EVOGUARD_OIDC_ISSUER"].strip()
        algorithm = "RS256"
        uri = env["EVOGUARD_JWKS_URL"]
        parts = urlsplit(uri)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None:
            raise ValueError("Expected an HTTPS JWKS endpoint")
        if algorithm not in jwt.algorithms.get_default_algorithms():
            raise RuntimeError("Install PyJWT with crypto support")
        keys = jwt.PyJWKClient(uri, timeout=5)
    else:
        raise ValueError("Unsupported authentication mode")
    if not issuer or not audience:
        raise ValueError("Issuer and audience required")

    def verify(token):
        key = secret if algorithm == "HS256" else keys.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=[algorithm], issuer=issuer,
                            audience=audience, options={"require": [
                                "exp", "iss", "aud", "sub", "tenant_id"]})
        for name in ("exp", "iat", "nbf"):
            if name in claims:
                value = claims[name]
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError("Invalid timestamp")
        tenant, actor = claims["tenant_id"], claims["sub"]
        roles = claims.get("roles", [])
        if not isinstance(tenant, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tenant):
            raise ValueError("Invalid tenant")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("Invalid subject")
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            raise ValueError("Invalid roles")
        return {"tenant": tenant, "actor": actor, "roles": roles}

    return verify

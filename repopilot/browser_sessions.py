"""Issue signed browser credentials backed by individually revocable Redis sessions."""
import asyncio
import hashlib
import os
from pathlib import Path
import re
from time import time
from uuid import uuid4

import bcrypt
import jwt
from redis.asyncio import Redis

COOKIE = "__Host-repopilot"
LIFETIME = 12 * 60 * 60
AUDIENCE = "repopilot-web"


class BrowserSessions:
    """Validate a signed JWT, an active Redis record and the current account password hash."""
    def __init__(self, origin):
        key = os.getenv("REPOPILOT_JWT_SECRET", "")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", key):
            raise ValueError("REPOPILOT_JWT_SECRET must contain 32 random bytes encoded as hex")
        self.key = bytes.fromhex(key)
        self.origin = origin
        self.file = Path(os.environ["REPOPILOT_PASSWORD_FILE"])
        self.redis = Redis.from_url(os.environ["AUTH_REDIS_URL"], socket_connect_timeout=2, socket_timeout=2)
        self.dummy = bcrypt.hashpw(os.urandom(32), bcrypt.gensalt(rounds=10))

    def password_hash(self, login):
        """Read the bcrypt hash for this htpasswd account, observing password changes and removals."""
        for line in self.file.read_bytes().splitlines():
            name, sep, hashed = line.partition(b":")
            if sep and name == login.encode() and hashed.startswith((b"$2a$", b"$2b$", b"$2y$")):
                return hashed
        return None

    async def login(self, login, password):
        """Issue a fresh device credential after validating a password. Return None for invalid credentials."""
        hashed = self.password_hash(login)
        candidate = password.encode()
        if not candidate or len(candidate) > 72:
            return None
        if not await asyncio.to_thread(bcrypt.checkpw, candidate, hashed or self.dummy) or hashed is None:
            return None
        now = int(time())
        token_id = uuid4().hex
        claims = dict(iss=self.origin, aud=AUDIENCE, sub=login, jti=token_id, iat=now, exp=now + LIFETIME)
        token = jwt.encode(claims, self.key, algorithm="HS256")
        await self.redis.set("repopilot:auth:" + token_id, hashlib.sha256(hashed).digest(), ex=LIFETIME)
        return token

    def claims(self, token):
        """Accept only unexpired credentials signed for this exact site and audience."""
        if not token or len(token) > 4096:
            return None
        try:
            return jwt.decode(token, self.key, algorithms=["HS256"], issuer=self.origin, audience=AUDIENCE,
                              options={"require": ["iss", "aud", "sub", "jti", "iat", "exp"]})
        except jwt.InvalidTokenError:
            return None

    async def identify(self, token):
        """Resolve a valid, unrevoked device session to its existing Basic Auth login name."""
        claims = self.claims(token)
        if claims:
            stored = await self.redis.get("repopilot:auth:" + claims["jti"])
            hashed = self.password_hash(claims["sub"]) if stored else None
            if hashed and stored == hashlib.sha256(hashed).digest():
                return claims["sub"]
        return None

    async def revoke(self, token):
        """Invalidate this device's credential, including copies presented by other clients."""
        if claims := self.claims(token):
            await self.redis.delete("repopilot:auth:" + claims["jti"])

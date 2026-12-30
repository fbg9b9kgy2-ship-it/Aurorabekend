import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl
from fastapi import HTTPException

def verify_init_data(init_data, bot_token, max_age_seconds=300):
    if not bot_token:
        raise HTTPException(503, "Telegram bot is not configured")
    if len(init_data) > 16384:
        raise HTTPException(401, "Invalid initData")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate keys")
        received = data.pop("hash")
        auth_date = int(data["auth_date"])
        now = int(time.time())
        if auth_date > now + 30 or now - auth_date > max_age_seconds:
            raise ValueError("expired")
        signed = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        expected = hmac.new(key, signed.encode(), hashlib.sha256).hexdigest()
        if len(received) != 64 or not received.isascii() or not hmac.compare_digest(expected, received):
            raise ValueError("invalid signature")
        user = json.loads(data["user"])
        if type(user.get("id")) is not int or not (0 < user["id"] < 2**52):
            raise ValueError("invalid user")
        return {"user": user, "start_param": data.get("start_param"), "hash": received}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HTTPException(401, "Invalid or expired initData") from exc

def verify_ads_s2s_signature(payload, signature, secret):
    if not secret or not signature or len(signature) != 64 or not signature.isascii():
        return False
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())

# Redis server time and unique sequence avoid same-millisecond collisions.
RATE_LIMIT_LUA = """
local key = KEYS[1]
local seq = KEYS[2]
local w = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - w)
if redis.call('ZCARD', key) >= limit then return 0 end
local id = redis.call('INCR', seq)
redis.call('ZADD', key, now, tostring(now)..'-'..tostring(id))
redis.call('PEXPIRE', key, w)
redis.call('PEXPIRE', seq, w)
return 1
"""

async def enforce_sliding_window(redis, user_id, limit=3, window_seconds=60, scope="gen"):
    allowed = await redis.eval(RATE_LIMIT_LUA, 2, f"rl:{{{scope}:{user_id}}}:events",
        f"rl:{{{scope}:{user_id}}}:seq", window_seconds * 1000, limit)
    if int(allowed) != 1:
        raise HTTPException(429, "Rate limit exceeded")

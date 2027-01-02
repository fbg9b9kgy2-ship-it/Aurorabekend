"""Bounded logical backup of Redis business records, never authentication state."""
import asyncio
import base64
import binascii
import json
import os
import re
from datetime import datetime, timezone

from redis.asyncio import Redis

PREFIXES = ("aura:acquisition:", "aura:referral:", "creator:review:")
KEY_RE = re.compile(r"(?:aura:acquisition:|aura:referral:|creator:review:)[1-9][0-9]{0,18}")
MAX_KEYS = 1000
MAX_VALUE = 16384
MAX_MANIFEST = 1024 * 1024
FORMAT = "aura-redis-v1"
# Atomic bounded read: no oversized GET; preserve absolute expiry using server time.
READ = """
local t=redis.call('TYPE',KEYS[1]).ok
if t=='none' then return {} end
if t~='string' then return redis.error_reply('invalid backup key type') end
if redis.call('STRLEN',KEYS[1])>tonumber(ARGV[1]) then return redis.error_reply('backup value too large') end
local ttl=redis.call('PTTL',KEYS[1])
if ttl==-2 or ttl==0 then return {} end
local now=redis.call('TIME')
local expiry=0
if ttl>0 then expiry=tonumber(now[1])*1000+math.floor(tonumber(now[2])/1000)+ttl end
return {redis.call('GET',KEYS[1]),expiry}
"""


async def snapshot(cache):
    entries = []
    seen = set()
    payload_size = 0
    scan_calls = 0
    for prefix in PREFIXES:
        cursor = 0
        while True:
            scan_calls += 1
            if scan_calls > 1000:
                raise ValueError("Redis backup scan limit exceeded")
            cursor, keys = await cache.scan(cursor, match=prefix+"*", count=100)
            for raw_key in keys:
                key = raw_key.decode("ascii") if isinstance(raw_key, bytes) else raw_key
                if not KEY_RE.fullmatch(key) or key in seen:
                    continue
                seen.add(key)
                if len(seen) > MAX_KEYS:
                    raise ValueError("Redis backup key limit exceeded")
                result = await cache.eval(READ, 1, key, MAX_VALUE)
                if not result:
                    continue
                value, expiry = result
                # Connection is binary-safe, and only explicitly approved key families.
                entry = {"key": key, "value": base64.b64encode(value).decode("ascii"), "expires_at_ms": expiry}
                payload_size += len(json.dumps(entry))
                if payload_size > MAX_MANIFEST - 512:
                    raise ValueError("Redis backup size limit exceeded")
                entries.append(entry)
            if cursor == 0:
                break
    data = json.dumps({"format": FORMAT, "entries": sorted(entries, key=lambda e:e["key"])},
                      separators=(",", ":"), ensure_ascii=True).encode("ascii")
    if len(data) > MAX_MANIFEST:
        raise ValueError("Redis backup size limit exceeded")
    return data


def validate(data):
    """Validate whole manifest before any restore; returns decoded records."""
    if not isinstance(data, bytes) or len(data) > MAX_MANIFEST:
        raise ValueError("Invalid Redis archive size")
    try:
        obj = json.loads(data)
        if type(obj) is not dict or set(obj) != {"format", "entries"} or obj["format"] != FORMAT:
            raise ValueError("Invalid Redis manifest")
        entries = obj["entries"]
        if type(entries) is not list or len(entries) > MAX_KEYS:
            raise ValueError("Invalid Redis entries")
        output = []
        seen = set()
        for entry in entries:
            if type(entry) is not dict or set(entry) != {"key", "value", "expires_at_ms"}:
                raise ValueError("Invalid Redis entry")
            key, value, expiry = entry["key"], entry["value"], entry["expires_at_ms"]
            if type(key) is not str or not KEY_RE.fullmatch(key) or key in seen:
                raise ValueError("Unapproved or duplicate Redis key")
            if type(value) is not str or len(value) > ((MAX_VALUE+2)//3)*4:
                raise ValueError("Invalid Redis value")
            raw = base64.b64decode(value, validate=True)
            if len(raw) > MAX_VALUE or type(expiry) is not int or not 0 <= expiry <= 253402300799999:
                raise ValueError("Invalid Redis value or expiry")
            seen.add(key)
            output.append((key, raw, expiry))
        return output
    except (TypeError, KeyError, UnicodeError, binascii.Error) as exc:
        raise ValueError("Invalid Redis archive") from exc


async def encrypt(data, recipient, directory):
    validate(data)
    path = directory / ("aura-redis-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".json.age")
    env = {k:v for k,v in os.environ.items() if k in ("PATH", "HOME", "LANG")}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            child = await asyncio.create_subprocess_exec("age", "-r", recipient, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=out, stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(child.communicate(data), timeout=30)
                if child.returncode != 0:
                    raise RuntimeError("Redis encryption failed")
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        raise


async def export(settings, directory):
    cache = Redis.from_url(settings.redis_url, decode_responses=False, socket_timeout=3, socket_connect_timeout=3)
    try:
        data = await asyncio.wait_for(snapshot(cache), timeout=20)
    finally:
        await cache.aclose()
    count = len(validate(data))
    return await encrypt(data, settings.backup_age_recipient, directory), count

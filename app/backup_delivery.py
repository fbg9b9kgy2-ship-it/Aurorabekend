"""Owner-only encrypted backups; no external services or live payment calls."""
import asyncio
import logging
import os
import re
import signal
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import httpx

from app import redis_backup

log = logging.getLogger("aura")
MAX_BYTES = 10 * 1024 * 1024
PRODUCTION_ENV = "ba4d0308-eb27-4463-b3be-2a041b3a0c30"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "encrypted_backup.py"


def valid_age_recipient(recipient):
    """Traditional X25519 age recipient: Bech32 checksum + canonical 32-byte encoding."""
    charset = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
    if not isinstance(recipient, str) or len(recipient) != 62 or not recipient.startswith("age1"):
        return False
    try:
        data = [charset.index(c) for c in recipient[4:]]
    except ValueError:
        return False
    if data[51] & 15:  # 4 padding bits for a 32-byte X25519 key
        return False
    hrp = "age"
    values = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp] + data
    checksum = 1
    generators = (0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)
    for value in values:
        top = checksum >> 25
        checksum = (checksum & 0x1ffffff) << 5 ^ value
        for index, generator in enumerate(generators):
            if (top >> index) & 1:
                checksum ^= generator
    return checksum == 1


def delivery_health(enabled, last, now):
    """Daily UTC deadline, with two hours for the scheduled delivery."""
    if not enabled:
        return "disabled"
    try:
        if isinstance(last, bytes):
            last = last.decode("ascii")
        value = datetime.fromisoformat(last)
        if value.tzinfo is not None and value.astimezone(timezone.utc).date() == now.date() and value <= now:
            return "ok"
    except (TypeError, ValueError, UnicodeError):
        pass
    return "pending" if now.hour < 5 else "overdue"


async def backup_status(settings, cache):
    """Owner-only caller; never return recipient, chat ID or DB configuration."""
    enabled = owner_chat(settings, os.getenv("RAILWAY_ENVIRONMENT_ID")) is not None
    redis_enabled = enabled and settings.backup_redis_enabled
    last = await cache.get("aura:backup:last-delivered")
    redis_last = await cache.get("aura:backup:last-redis-delivered")
    now = datetime.now(timezone.utc)
    return {
        "enabled": enabled,
        "postgres_health": delivery_health(enabled, last, now),
        "redis_health": delivery_health(redis_enabled, redis_last, now),
        "key_valid": valid_age_recipient(settings.backup_age_recipient),
        "key_confirmed": settings.backup_key_confirmed,
        "last_delivered": last,
        "last_failed": await cache.get("aura:backup:last-failed"),
        "max_bytes": MAX_BYTES,
        "redis_enabled": redis_enabled,
        "redis_last_delivered": redis_last,
        "redis_last_failed": await cache.get("aura:backup:last-redis-failed"),
    }


def owner_chat(settings, environment_id):
    # Only the verified production bot and exactly one configured owner.
    if not settings.backup_delivery_enabled or not settings.backup_key_confirmed or environment_id != PRODUCTION_ENV:
        return None
    if settings.railway_environment_name != "production" or not settings.production_bot_sync_enabled:
        return None
    admin = settings.aura_admin_ids.strip()
    chat = settings.backup_telegram_chat_id
    recipient = settings.backup_age_recipient
    if not re.fullmatch(r"[1-9][0-9]{0,18}", admin) or str(chat) != admin:
        return None
    if not valid_age_recipient(recipient) or not settings.bot_token:
        return None
    return chat


async def send_archive(settings, chat, archive, *, transport=None, kind="PostgreSQL"):
    if kind not in ("PostgreSQL", "Redis"):
        raise ValueError("Invalid archive kind")
    # Only ciphertext <= configured traffic budget; never send a raw database dump.
    if owner_chat(settings, PRODUCTION_ENV) != chat:
        raise RuntimeError("Unapproved backup destination")
    if not archive.is_file() or not 0 < archive.stat().st_size <= MAX_BYTES:
        raise RuntimeError("Invalid backup size")
    with archive.open("rb") as f:
        if f.read(21) != b"age-encryption.org/v1":
            raise RuntimeError("Expected encrypted age archive")
    url = "https://api.telegram.org/bot" + settings.bot_token
    async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10), trust_env=False, transport=transport) as client:
        result = await client.post(url + "/getChat", json={"chat_id": chat})
        result.raise_for_status()
        payload = result.json()
        target = payload.get("result") or {}
        if payload.get("ok") is not True or target.get("type") != "private" or target.get("id") != chat:
            raise RuntimeError("Owner private chat could not be verified")
        with archive.open("rb") as f:
            result = await client.post(
                url + "/sendDocument",
                data={"chat_id": str(chat), "caption": f"AURA VIBE · зашифрованная резервная копия {kind} (UTC). Храни закрытый ключ отдельно."},
                files={"document": (archive.name, f, "application/octet-stream")},
            )
        result.raise_for_status()
        payload = result.json()
        if payload.get("ok") is not True or (payload.get("result") or {}).get("chat", {}).get("id") != chat:
            raise RuntimeError("Telegram did not confirm delivery")


async def create_and_deliver(settings, chat):
    with tempfile.TemporaryDirectory(prefix="aura-backup-") as root:
        # Only runtime DB credentials; never the migration/admin DB URL.
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR")}
        env.update(BACKUP_DATABASE_URL=settings.database_url, BACKUP_AGE_RECIPIENT=settings.backup_age_recipient,
                   BACKUP_DIRECTORY=root, BACKUP_MAX_BYTES=str(MAX_BYTES))
        child = await asyncio.create_subprocess_exec(
            sys.executable, str(SCRIPT), env=env, start_new_session=True,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            if await asyncio.wait_for(child.wait(), timeout=120) != 0:
                raise RuntimeError("Backup subprocess failed")
            archives = list(Path(root).glob("aura-postgres-*.dump.age"))
            if len(archives) != 1:
                raise RuntimeError("Missing single encrypted backup")
            await send_archive(settings, chat, archives[0])
            size = archives[0].stat().st_size
            log.warning("AURA_BACKUP_DELIVERED bytes=%s", size)
            if size >= MAX_BYTES * 0.8:
                log.warning("AURA_BACKUP_NEAR_LIMIT kind=postgres bytes=%s", size)
        finally:
            if child.returncode is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await child.wait()


async def create_and_deliver_redis(settings, chat):
    with tempfile.TemporaryDirectory(prefix="aura-redis-backup-") as root:
        archive, count = await redis_backup.export(settings, Path(root))
        await send_archive(settings, chat, archive, kind="Redis")
        size = archive.stat().st_size
        log.warning("AURA_REDIS_BACKUP_DELIVERED keys=%s bytes=%s", count, size)
        if size >= MAX_BYTES * 0.8:
            log.warning("AURA_BACKUP_NEAR_LIMIT kind=redis bytes=%s", size)


async def backup_tick(settings, cache, now, *, deliver=create_and_deliver, deliver_redis=create_and_deliver_redis):
    chat = owner_chat(settings, os.getenv("RAILWAY_ENVIRONMENT_ID"))
    if chat is None or now.hour < 3:
        return
    # Independent daily locks: a failure or earlier PostgreSQL run does not suppress Redis.
    key = "aura:backup:attempt:" + now.date().isoformat()
    if await cache.set(key, "1", nx=True, ex=172800):
        try:
            await deliver(settings, chat)
            await cache.set("aura:backup:last-delivered", now.isoformat(), ex=604800)
        except Exception:
            log.error("AURA_BACKUP_FAILED check owner chat, TLS, age key or size limit")
            await cache.set("aura:backup:last-failed", now.isoformat(), ex=604800)
    if settings.backup_redis_enabled:
        key = "aura:backup:redis-attempt:" + now.date().isoformat()
        if await cache.set(key, "1", nx=True, ex=172800):
            try:
                await deliver_redis(settings, chat)
                await cache.set("aura:backup:last-redis-delivered", now.isoformat(), ex=604800)
            except Exception:
                log.error("AURA_REDIS_BACKUP_FAILED check owner chat, age or archive limits")
                await cache.set("aura:backup:last-redis-failed", now.isoformat(), ex=604800)


async def monitor_delivery(settings, cache, now):
    if owner_chat(settings, os.getenv("RAILWAY_ENVIRONMENT_ID")) is None or now.hour < 5:
        return
    for kind, enabled, key in (
        ("postgres", True, "aura:backup:last-delivered"),
        ("redis", settings.backup_redis_enabled, "aura:backup:last-redis-delivered"),
    ):
        if delivery_health(enabled, await cache.get(key), now) == "overdue":
            if await cache.set("aura:backup:overdue:" + kind + ":" + now.date().isoformat(), "1", nx=True, ex=172800):
                log.error("AURA_BACKUP_OVERDUE kind=%s", kind)


async def backup_loop(settings, cache):
    if owner_chat(settings, os.getenv("RAILWAY_ENVIRONMENT_ID")) is None:
        log.warning("AURA_BACKUP_DISABLED missing or invalid owner/key configuration")
        return
    while True:
        try:
            await backup_tick(settings, cache, datetime.now(timezone.utc))
        except Exception:
            log.error("AURA_BACKUP_SCHEDULER_FAILED")
        try:
            await monitor_delivery(settings, cache, datetime.now(timezone.utc))
        except Exception:
            log.error("AURA_BACKUP_MONITOR_FAILED")
        await asyncio.sleep(60)

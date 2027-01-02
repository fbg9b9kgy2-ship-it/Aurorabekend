"""Opt-in, one-shot readonly production reconciliation; no user-level logs."""
import asyncio
import logging
import os
import re
from pathlib import Path
from app.backup_delivery import owner_chat, PRODUCTION_ENV

log = logging.getLogger("aura")
SQL = Path(__file__).resolve().parents[1] / "scripts" / "restore_audit.sql"
RUN_KEY = "aura:recovery:audit:20270102-v1"


async def run_audit(settings, pool, cache):
    # Explicitly opted-in, verified owner, production only, no monetization.
    if not settings.recovery_audit_enabled or owner_chat(settings, os.getenv("RAILWAY_ENVIRONMENT_ID")) is None:
        return
    if any((settings.payments_enabled, settings.market_payments_enabled,
            settings.ai_sales_enabled, settings.rewarded_enabled)):
        return
    try:
        if not await cache.set(RUN_KEY, "1", nx=True, ex=86400):
            return
        # SQL is checked-in trusted code. The offline script uses the same query.
        full = SQL.read_text()
        query = full.split("WITH required(name)", 1)[1].rsplit("COMMIT;", 1)[0]
        query = "WITH required(name)" + query.strip("\n")
        async with asyncio.timeout(65):
            async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
                await conn.execute("SET LOCAL statement_timeout='60s'")
                rows = await conn.fetch(query)
        if len(rows) != 25:
            raise RuntimeError("Incomplete audit")
        failures = reviews = 0
        for row in rows:
            severity, name, n = row["severity"], row["check_name"], row["n"]
            if severity not in ("fail","review","info") or not re.fullmatch(r"[a-z_]+", name) or type(n) is not int or n < 0:
                raise RuntimeError("Invalid audit result")
            failures += int(severity == "fail" and n > 0)
            reviews += int(severity == "review" and n > 0)
            log.warning("AURA_RECOVERY_AUDIT %s %s=%s", severity, name, n)
        log.warning("AURA_RECOVERY_AUDIT_COMPLETE failed_checks=%s review_checks=%s", failures, reviews)
    except Exception:
        log.error("AURA_RECOVERY_AUDIT_FAILED")

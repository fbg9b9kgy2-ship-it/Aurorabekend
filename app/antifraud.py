"""Staging-only, explainable anti-abuse signals. No identity attribution or automatic bans."""
import asyncio
import logging
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from app.admin import is_admin, restriction
from app.config import settings
from app.creative_orders import safe_text
from app.security import enforce_sliding_window
from app.test_wallet import sandbox_open

NEW_ACCOUNT_DAILY_LIMIT = 20
SCAN_LIMIT = 100
CASE_CAP = 3000
MONITOR_INTERVAL = 15 * 60
MONITOR_POLL = 60
RUN_LOG_CAP = 250
log = logging.getLogger("aura.antifraud")

async def guard_new_reaction(conn,cache,uid):
    if sandbox_open() and await conn.fetchval(
        "SELECT created_at>now()-interval '24 hours' FROM users WHERE telegram_id=$1",uid
    ):
        # Count new positive actions only. Retrying an existing reaction and
        # removing a reaction do not consume the allowance; re-adding does.
        await enforce_sliding_window(cache,uid,NEW_ACCOUNT_DAILY_LIMIT,86400,"new-account-reactions")

# Use the user's age in Aura at the time of the event, not Telegram account age.
# Same-referrer clusters are correlation, NOT proof of common ownership.
SIGNALS_SQL = """
WITH recent_likes AS (
    SELECT l.submission_id target,u.referrer_id,l.user_id actor,s.owner_id author,
           u.created_at>l.created_at-interval '24 hours' fresh
    FROM market_likes l JOIN users u ON u.telegram_id=l.user_id
    JOIN creator_submissions s ON s.submission_id=l.submission_id
    WHERE l.created_at>now()-interval '24 hours' AND s.owner_id<>l.user_id
), recent_votes AS (
    SELECT v.entry_id target,u.referrer_id,v.voter_id actor,e.owner_id author,v.week_start,
           u.created_at>v.created_at-interval '24 hours' fresh
    FROM contest_votes v JOIN users u ON u.telegram_id=v.voter_id
    JOIN contest_entries e ON e.entry_id=v.entry_id
    WHERE v.created_at>now()-interval '24 hours' AND e.owner_id<>v.voter_id
), like_clusters AS (
    SELECT target,count(*) n FROM recent_likes WHERE referrer_id IS NOT NULL
    GROUP BY target,referrer_id HAVING count(*)>=3
), vote_clusters AS (
    SELECT target,count(*) n FROM recent_votes WHERE referrer_id IS NOT NULL
    GROUP BY target,referrer_id HAVING count(*)>=3
), like_edges AS (
    SELECT actor,author FROM recent_likes GROUP BY actor,author HAVING count(*)>=2
), reciprocal_likes AS (
    SELECT a.actor,count(*)+1 n FROM like_edges a JOIN like_edges b
      ON a.actor=b.author AND a.author=b.actor GROUP BY a.actor HAVING count(*)>=2
), vote_cycles AS (
    SELECT DISTINCT a.actor FROM recent_votes a
    JOIN recent_votes b ON b.actor=a.author AND b.week_start=a.week_start
    JOIN recent_votes c ON c.actor=b.author AND c.author=a.actor AND c.week_start=a.week_start
    WHERE a.actor<b.actor AND a.actor<c.actor AND b.actor<>c.actor
), signals AS (
    SELECT 'like_referral_cluster' kind,target,max(n) n FROM like_clusters GROUP BY target
    UNION ALL SELECT 'vote_referral_cluster',target,max(n) FROM vote_clusters GROUP BY target
    UNION ALL SELECT 'like_new_accounts',target,count(*) FROM recent_likes WHERE fresh GROUP BY target HAVING count(*)>=5
    UNION ALL SELECT 'vote_new_accounts',target,count(*) FROM recent_votes WHERE fresh GROUP BY target HAVING count(*)>=5
    UNION ALL SELECT 'referral_burst',r.creator_key,count(*) FROM users u
        JOIN users r ON r.telegram_id=u.referrer_id WHERE u.created_at>now()-interval '24 hours'
        GROUP BY r.creator_key HAVING count(*)>=5
    UNION ALL SELECT 'reciprocal_like_cluster',u.creator_key,r.n FROM reciprocal_likes r JOIN users u ON u.telegram_id=r.actor
    UNION ALL SELECT 'vote_cycle',u.creator_key,3 FROM vote_cycles v JOIN users u ON u.telegram_id=v.actor
    UNION ALL SELECT 'follow_referral_cluster',target,max(n) FROM (
        SELECT a.creator_key target,count(*) n FROM creator_follows f
        JOIN users u ON u.telegram_id=f.user_id JOIN users a ON a.telegram_id=f.author_id
        WHERE f.created_at>now()-interval '24 hours' AND u.referrer_id IS NOT NULL
        GROUP BY a.creator_key,u.referrer_id HAVING count(*)>=3
    ) clusters GROUP BY target
    UNION ALL SELECT 'follow_new_accounts',a.creator_key,count(*) FROM creator_follows f
        JOIN users u ON u.telegram_id=f.user_id JOIN users a ON a.telegram_id=f.author_id
        WHERE f.created_at>now()-interval '24 hours' AND u.created_at>f.created_at-interval '24 hours'
        GROUP BY a.creator_key HAVING count(*)>=5
)
SELECT s.kind,s.target,s.n,c.case_id FROM signals s
LEFT JOIN antifraud_cases c ON c.kind=s.kind AND c.target_key=s.target
    AND c.scan_day=(now() AT TIME ZONE 'UTC')::date
WHERE c.case_id IS NULL OR (c.status='pending' AND s.n>c.evidence_count)
ORDER BY (c.case_id IS NULL),s.n DESC,s.kind,s.target LIMIT $1
"""

def monitor_enabled():
    # Require both the immutable staging ID and the Railway staging name.
    return sandbox_open() and settings.railway_environment_name == "staging"

async def scan_once(conn, automatic=False):
    """Caller owns a transaction. One shared lock prevents concurrent scans."""
    if not sandbox_open() or (automatic and not monitor_enabled()):
        return None
    if not await conn.fetchval("SELECT pg_try_advisory_xact_lock(61435,1)"):
        return {"status":"busy","automatic_sanctions":False}
    if automatic and await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM antifraud_scan_log WHERE source='automatic' AND ran_at>now()-($1*interval '1 second'))",
        MONITOR_INTERVAL
    ):
        return None
    status="success"
    created=updated=detected=0
    limited=False
    try:
        # Savepoint: a bounded query failure is rolled back independently so
        # the journal can record the failed run without leaking error details.
        async with conn.transaction():
            await conn.execute("SET LOCAL statement_timeout='4s'")
            day=await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
            existing=await conn.fetchval("SELECT count(*) FROM antifraud_cases")
            today=await conn.fetchval("SELECT count(*) FROM antifraud_cases WHERE scan_day=$1",day)
            rows=await conn.fetch(SIGNALS_SQL,SCAN_LIMIT+1)
            detected=len(rows[:SCAN_LIMIT])
            remaining=max(0,min(SCAN_LIMIT-today,CASE_CAP-existing))
            for row in rows[:SCAN_LIMIT]:
                if row["case_id"] is not None:
                    if await conn.fetchval("""UPDATE antifraud_cases SET evidence_count=$2
                        WHERE case_id=$1 AND status='pending' AND evidence_count<$2 RETURNING 1""",
                        row["case_id"],row["n"]):
                        updated+=1
                    continue
                if created>=remaining:
                    continue
                if await conn.fetchval("""INSERT INTO antifraud_cases(kind,target_key,scan_day,evidence_count)
                    VALUES($1,$2,$3,$4) ON CONFLICT(kind,target_key,scan_day) DO NOTHING RETURNING 1""",
                    row["kind"],row["target"],day,row["n"]):
                    created+=1
            limited=len(rows)>SCAN_LIMIT or today+created>=SCAN_LIMIT or existing+created>=CASE_CAP
    except asyncpg.PostgresError as exc:
        status="failed"
        created=updated=detected=0
        limited=False
        log.warning("antifraud scan failed: %s",type(exc).__name__)
    await conn.execute("""INSERT INTO antifraud_scan_log(source,status,created_count,detected_count,limited,updated_count)
        VALUES($1,$2,$3,$4,$5,$6)""","automatic" if automatic else "manual",status,created,detected,limited,updated)
    # Only the module's own journal is pruned. Review decisions remain intact.
    await conn.execute("""DELETE FROM antifraud_scan_log WHERE run_id IN
        (SELECT run_id FROM antifraud_scan_log ORDER BY run_id DESC OFFSET $1)""",RUN_LOG_CAP)
    return {"status":status,"created":created,"updated":updated,"detected":detected,"limited":limited,"automatic_sanctions":False}

async def monitor_loop(pool):
    """Run inside the existing API process: no extra service or external calls."""
    while True:
        if monitor_enabled():
            try:
                async with asyncio.timeout(12):
                    async with pool.acquire() as conn,conn.transaction():
                        result=await scan_once(conn,automatic=True)
                    if result and result["status"]!="busy":
                        log.info("antifraud automatic scan status=%s created=%s",result["status"],result["created"])
            except Exception as exc:
                # If the DB is unavailable no journal write is possible. The
                # owner panel will mark the last successful scan as stale.
                log.warning("antifraud monitor unavailable: %s",type(exc).__name__)
        await asyncio.sleep(MONITOR_POLL)

async def monitor_status(conn):
    rows=await conn.fetch("""SELECT source,status,created_count,detected_count,limited,ran_at,updated_count
        FROM antifraud_scan_log ORDER BY run_id DESC LIMIT 10""")
    last_auto=await conn.fetchrow("SELECT status,ran_at FROM antifraud_scan_log WHERE source='automatic' ORDER BY run_id DESC LIMIT 1")
    last_success=await conn.fetchval("SELECT max(ran_at) FROM antifraud_scan_log WHERE status='success' AND source='automatic'")
    now=await conn.fetchval("SELECT now()")
    enabled=monitor_enabled()
    health="disabled" if not enabled else (
        "waiting" if not last_auto else "failed" if last_auto["status"]=="failed" else
        "stale" if last_success is None or (now-last_success).total_seconds()>MONITOR_INTERVAL*2 else "healthy"
    )
    return {"enabled":enabled,"health":health,"interval_minutes":MONITOR_INTERVAL//60,
            "last_success":last_success,"runs":[dict(r) for r in rows]}

class ReviewIn(BaseModel):
    decision: Literal["reviewed","dismissed"]
    reason: str = Field(min_length=3,max_length=300)

def install(app,get_user,get_db,get_cache,lock_user):
    async def gate(conn,uid):
        if not sandbox_open():
            raise HTTPException(404,"AntiFraud beta unavailable")
        if not is_admin(uid) or await restriction(conn,uid) or await conn.fetchval(
            "SELECT is_frozen FROM users WHERE telegram_id=$1",uid
        ) is not False:
            raise HTTPException(403,"Administrator access required")

    @app.post("/api/admin/antifraud/scan")
    async def scan(uid=Depends(get_user)):
        await enforce_sliding_window(get_cache(),uid,6,60,"antifraud-scan")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await gate(conn,uid)
            result=await scan_once(conn)
        if not result or result["status"]=="failed":
            return JSONResponse({"detail":"AntiFraud scan failed; retry later"},status_code=503)
        if result["status"]=="busy":
            raise HTTPException(409,"AntiFraud scan already running")
        return result

    @app.get("/api/admin/antifraud")
    async def queue(status:Literal["pending","reviewed","dismissed"]="pending",offset:int=0,uid=Depends(get_user)):
        if not 0<=offset<=CASE_CAP:
            raise HTTPException(400,"Invalid offset")
        await enforce_sliding_window(get_cache(),uid,30,60,"antifraud-read")
        async with get_db().acquire() as conn:
            await gate(conn,uid)
            rows=await conn.fetch("""SELECT case_id,kind,target_key,scan_day,evidence_count,status,
                decision_reason,created_at,reviewed_at FROM antifraud_cases
                WHERE status=$1 ORDER BY created_at DESC,case_id DESC LIMIT 26 OFFSET $2""",status,offset)
            finance=await conn.fetchval("SELECT count(*) FROM market_sale_reviews WHERE status='pending'")
            monitor=await monitor_status(conn)
        return {"items":[dict(r) for r in rows[:25]],"has_more":len(rows)>25,
                "financial_reviews_pending":finance,"automatic_sanctions":False,"monitor":monitor}

    @app.post("/api/admin/antifraud/{case_id}/review")
    async def review(case_id:UUID,body:ReviewIn,uid=Depends(get_user)):
        reason=body.reason.strip()
        try:
            safe_text(reason)
        except ValueError:
            raise HTTPException(422,"Invalid review reason")
        if len(reason)<3:
            raise HTTPException(400,"Review reason required")
        await enforce_sliding_window(get_cache(),uid,20,60,"antifraud-review")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await gate(conn,uid)
            row=await conn.fetchrow("SELECT status,decision_reason FROM antifraud_cases WHERE case_id=$1 FOR UPDATE",case_id)
            if not row:
                raise HTTPException(404,"Risk case unavailable")
            if row["status"]==body.decision and row["decision_reason"]==reason:
                return {"status":body.decision}
            if row["status"]!="pending":
                raise HTTPException(409,"Risk case already reviewed")
            await conn.execute("""UPDATE antifraud_cases SET status=$2,decision_reason=$3,
                reviewed_by=$4,reviewed_at=now() WHERE case_id=$1""",case_id,body.decision,reason,uid)
        return {"status":body.decision}

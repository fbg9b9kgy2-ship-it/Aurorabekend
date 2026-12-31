"""Staging-only, explainable anti-abuse signals. No identity attribution or automatic bans."""
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from app.admin import is_admin, restriction
from app.creative_orders import safe_text
from app.security import enforce_sliding_window
from app.test_wallet import sandbox_open

NEW_ACCOUNT_DAILY_LIMIT = 20
SCAN_LIMIT = 100
CASE_CAP = 3000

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
    SELECT l.submission_id target,u.referrer_id,
           u.created_at>l.created_at-interval '24 hours' fresh
    FROM market_likes l JOIN users u ON u.telegram_id=l.user_id
    JOIN creator_submissions s ON s.submission_id=l.submission_id
    WHERE l.created_at>now()-interval '24 hours' AND s.owner_id<>l.user_id
), recent_votes AS (
    SELECT v.entry_id target,u.referrer_id,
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
), signals AS (
    SELECT 'like_referral_cluster' kind,target,max(n) n FROM like_clusters GROUP BY target
    UNION ALL SELECT 'vote_referral_cluster',target,max(n) FROM vote_clusters GROUP BY target
    UNION ALL SELECT 'like_new_accounts',target,count(*) FROM recent_likes WHERE fresh GROUP BY target HAVING count(*)>=5
    UNION ALL SELECT 'vote_new_accounts',target,count(*) FROM recent_votes WHERE fresh GROUP BY target HAVING count(*)>=5
    UNION ALL SELECT 'referral_burst',r.creator_key,count(*) FROM users u
        JOIN users r ON r.telegram_id=u.referrer_id WHERE u.created_at>now()-interval '24 hours'
        GROUP BY r.creator_key HAVING count(*)>=5
    UNION ALL SELECT 'follow_new_accounts',a.creator_key,count(*) FROM creator_follows f
        JOIN users u ON u.telegram_id=f.user_id JOIN users a ON a.telegram_id=f.author_id
        WHERE f.created_at>now()-interval '24 hours' AND u.created_at>f.created_at-interval '24 hours'
        GROUP BY a.creator_key HAVING count(*)>=5
)
SELECT kind,target,n FROM signals ORDER BY n DESC,kind,target LIMIT $1
"""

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
            await conn.execute("SELECT pg_advisory_xact_lock(61435,1)")
            await conn.execute("SET LOCAL statement_timeout='4s'")
            day=await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
            existing=await conn.fetchval("SELECT count(*) FROM antifraud_cases")
            today=await conn.fetchval("SELECT count(*) FROM antifraud_cases WHERE scan_day=$1",day)
            rows=await conn.fetch(SIGNALS_SQL,SCAN_LIMIT+1)
            created=0
            for row in rows[:SCAN_LIMIT]:
                if today+created>=SCAN_LIMIT or existing+created>=CASE_CAP:
                    break
                if await conn.fetchval("""INSERT INTO antifraud_cases(kind,target_key,scan_day,evidence_count)
                    VALUES($1,$2,$3,$4) ON CONFLICT(kind,target_key,scan_day) DO NOTHING RETURNING 1""",
                    row["kind"],row["target"],day,row["n"]):
                    created+=1
            return {"created":created,"detected":len(rows[:SCAN_LIMIT]),
                    "limited":len(rows)>SCAN_LIMIT or today+created>=SCAN_LIMIT or existing+created>=CASE_CAP,
                    "automatic_sanctions":False}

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
        return {"items":[dict(r) for r in rows[:25]],"has_more":len(rows)>25,
                "financial_reviews_pending":finance,"automatic_sanctions":False}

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

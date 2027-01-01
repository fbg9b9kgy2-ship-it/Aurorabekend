"""Bounded retail pricing and risk-review signals. No monetary transfer or payout."""
from typing import Literal
from uuid import UUID
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from app.admin import is_admin, restriction
from app.security import enforce_sliding_window

PRICE_TIERS = ((0,29),(10,39),(50,49),(150,69),(500,99))
BASE_PRICE=PRICE_TIERS[0][1]
MAX_PRICE=PRICE_TIERS[-1][1]

def market_price(settled_buyers: int) -> int:
    return next(price for minimum,price in reversed(PRICE_TIERS) if max(0,settled_buyers)>=minimum)

async def price_for_listing(conn, sid):
    count=await conn.fetchval("""SELECT count(DISTINCT buyer_id) FROM market_clean_sales
        WHERE listing_id=$1 AND available_at<=now() AND paid_at<=now()-interval '25 days'""",sid)
    return market_price(count)

# Pending evidence accumulates; recorded decisions and their evidence stay immutable.
RISK_UPSERT = """INSERT INTO market_sale_reviews(order_id,flags)
    VALUES($1,$2) ON CONFLICT(order_id) DO UPDATE SET flags=ARRAY(
        SELECT DISTINCT flag FROM unnest(market_sale_reviews.flags || excluded.flags) AS flag ORDER BY flag)
    WHERE market_sale_reviews.status='pending'"""

async def flag_sale(conn, order_id, buyer, author):
    """Call after ledger insert, in the payment transaction, under global market lock."""
    flags=[]
    linked=await conn.fetchval("""SELECT
        b.referrer_id=$2 OR bp.referrer_id=$2 OR a.referrer_id=$1 OR ap.referrer_id=$1
        FROM users b CROSS JOIN users a LEFT JOIN users bp ON bp.telegram_id=b.referrer_id
        LEFT JOIN users ap ON ap.telegram_id=a.referrer_id WHERE b.telegram_id=$1 AND a.telegram_id=$2""",buyer,author)
    if linked:
        flags.append("referral_link")
    recent=await conn.fetch("""SELECT s.order_id,s.author_id FROM creator_sales s JOIN orders o USING(order_id)
        WHERE o.user_id=$1 AND o.status='paid' AND o.paid_at>now()-interval '24 hours'""",buyer)
    same_author=[r for r in recent if r["author_id"]==author]
    for cluster,limit,flag in ((same_author,3,"concentrated_purchases"),(recent,6,"high_purchase_volume")):
        if len(cluster)>=limit:
            flags.append(flag)
            # Flag the complete burst, not just the order crossing the threshold.
            await conn.executemany(RISK_UPSERT,
                [(r["order_id"],[flag]) for r in cluster if r["order_id"]!=order_id])
    cohort=await conn.fetch("""SELECT s.order_id,o.user_id FROM creator_sales s
        JOIN orders o USING(order_id) JOIN users u ON u.telegram_id=o.user_id
        WHERE s.author_id=$2 AND o.status='paid' AND o.paid_at>now()-interval '24 hours'
        AND u.referrer_id=(SELECT referrer_id FROM users WHERE telegram_id=$1)""",buyer,author)
    if len({r["user_id"] for r in cohort})>=3:
        flags.append("shared_referrer_purchases")
        await conn.executemany(RISK_UPSERT,
            [(r["order_id"],["shared_referrer_purchases"]) for r in cohort if r["order_id"]!=order_id])
    reciprocal=await conn.fetch("""SELECT s.order_id FROM creator_sales s JOIN orders o USING(order_id)
        WHERE s.author_id=$1 AND o.user_id=$2 AND o.status='paid'""",buyer,author)
    if reciprocal:
        flags.append("reciprocal_purchases")
        # Both sides flagged; don't erase a previous recorded decision.
        await conn.executemany(RISK_UPSERT,
            [(r["order_id"],["reciprocal_purchases"]) for r in reciprocal])
    if await conn.fetchval("""SELECT 1 FROM users u WHERE u.telegram_id IN ($1,$2)
        AND (u.is_frozen OR EXISTS(SELECT 1 FROM active_account_restrictions r WHERE r.user_id=u.telegram_id)) LIMIT 1""",buyer,author):
        flags.append("restricted_account")
    if flags:
        await conn.execute(RISK_UPSERT,order_id,flags)

class RiskDecision(BaseModel):
    decision: Literal["cleared","blocked"]
    reason: str=Field(min_length=3,max_length=500)

def install(app,get_user,get_db,get_cache,lock_user):
    async def require_admin(conn,uid):
        if not is_admin(uid) or await restriction(conn,uid) or await conn.fetchval(
            "SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
            raise HTTPException(403,"Administrator access required")

    @app.get("/api/admin/economy")
    async def risk_queue(status:Literal["pending","cleared","blocked"]="pending",offset:int=0,uid=Depends(get_user)):
        if not 0<=offset<=500:
            raise HTTPException(400,"Invalid offset")
        async with get_db().acquire() as conn:
            await require_admin(conn,uid)
            rows=await conn.fetch("""SELECT r.order_id,r.flags,r.status,r.created_at,r.reviewed_at,r.decision_reason,
                o.status AS payment_status,o.user_id AS buyer_id,s.author_id,s.referral_id,s.gross_xtr,
                c.title,s.author_cents,s.referral_cents,s.available_at
                FROM market_sale_reviews r JOIN creator_sales s USING(order_id) JOIN orders o USING(order_id)
                JOIN creator_submissions c ON c.submission_id=s.listing_id
                WHERE r.status=$1 ORDER BY r.created_at DESC,r.order_id LIMIT 26 OFFSET $2""",status,offset)
            counts=await conn.fetchrow("""SELECT count(*) FILTER(WHERE r.status='pending' AND o.status='paid') pending,
                count(*) FILTER(WHERE r.status='blocked' AND o.status='paid') blocked,
                count(*) FILTER(WHERE r.status='cleared' AND o.status='paid') cleared
                FROM market_sale_reviews r JOIN orders o USING(order_id)""")
        return {"items":[dict(r)|{"can_review":r["status"]=="pending" and r["payment_status"]=="paid" and uid not in (r["buyer_id"],r["author_id"],r["referral_id"])} for r in rows[:25]],
                "has_more":len(rows)>25,"counts":dict(counts),"payouts_enabled":False}

    @app.post("/api/admin/economy/{oid}/decision")
    async def decide(oid:UUID,body:RiskDecision,uid=Depends(get_user)):
        reason=body.reason.strip()
        if len(reason)<3:
            raise HTTPException(400,"Decision reason required")
        await enforce_sliding_window(get_cache(),uid,8,60,"economy-review")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await require_admin(conn,uid)
            # Use the same serialization lock as payment/refund for market reviews.
            await conn.execute("SELECT pg_advisory_xact_lock(61431,1)")
            row=await conn.fetchrow("""SELECT r.status,o.status AS payment_status,o.user_id,s.author_id,s.referral_id
                FROM market_sale_reviews r JOIN creator_sales s USING(order_id) JOIN orders o USING(order_id)
                WHERE r.order_id=$1 FOR UPDATE OF r""",oid)
            if not row or row["status"]!="pending" or row["payment_status"]!="paid":
                raise HTTPException(409,"Review unavailable")
            if uid in (row["user_id"],row["author_id"],row["referral_id"]):
                raise HTTPException(403,"Cannot review own financial operation")
            await conn.execute("""UPDATE market_sale_reviews SET status=$2,reviewed_by=$3,decision_reason=$4,reviewed_at=now()
                WHERE order_id=$1""",oid,body.decision,uid,reason)
        return {"status":body.decision,"payouts_enabled":False}

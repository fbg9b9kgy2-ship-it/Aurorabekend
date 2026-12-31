"""Non-transferable AI entitlements, independent of HD exports and test currency."""
from app.config import settings

AI_PRODUCTS = {
    "sub_vip_monthly": {"title":"Aura VIP · 30 дней", "price":849, "units":60, "days":30, "hd":45, "kind":"vip"},
    "ai_pack_10": {"title":"10 AI-попыток · 90 дней", "price":49, "units":10, "days":90, "hd":0, "kind":"pack"},
    "ai_pack_30": {"title":"30 AI-попыток · 90 дней", "price":129, "units":30, "days":90, "hd":0, "kind":"pack"},
    "ai_pack_50": {"title":"50 AI-попыток · 90 дней", "price":199, "units":50, "days":90, "hd":0, "kind":"pack"},
}
PAID_USER_DAILY_LIMIT = 10
STORAGE_PER_CREDIT = 2202009
STORAGE_CAP = 150*1024*1024


def paid_daily_limit():
    return min(15, max(0,settings.image_paid_daily_limit))


async def quota_summary(conn, uid):
    rows = await conn.fetch("""SELECT kind,units_left,expires_at FROM ai_grants
        WHERE user_id=$1 AND status='active' AND expires_at>now() ORDER BY expires_at""", uid)
    return {"vip_until":max((r["expires_at"] for r in rows if r["kind"]=="vip"),default=None),
            "vip_ai_left":sum(r["units_left"] for r in rows if r["kind"]=="vip"),
            "pack_ai_left":sum(r["units_left"] for r in rows if r["kind"]=="pack"),
            "ai_credits_left":sum(r["units_left"] for r in rows),
            "ai_grants":[dict(r) for r in rows],
            "ai_paid_daily_left":max(0,PAID_USER_DAILY_LIMIT-await conn.fetchval("""SELECT count(*)
                FROM image_attempts WHERE owner_id=$1 AND ai_grant_order_id IS NOT NULL
                AND created_at>now()-interval '24 hours'""",uid))}


async def outstanding(conn, exclude_order=None):
    # Include checkout orders, which may settle even after sales have been switched off.
    grants=await conn.fetchval("""SELECT coalesce(sum(units_left),0) FROM ai_grants
        WHERE status='active' AND expires_at>now()""")
    orders=await conn.fetch("""SELECT product_code FROM orders WHERE status='checkout'
        AND ($1::uuid IS NULL OR order_id<>$1)""",exclude_order)
    return int(grants)+sum(AI_PRODUCTS.get(r["product_code"],{}).get("units",0) for r in orders)


async def storage_reserve(conn, exclude_order=None):
    running=await conn.fetchval("SELECT count(*) FROM image_attempts WHERE state='running' AND (ai_grant_order_id IS NOT NULL OR created_at>now()-interval '3 minutes')")
    return (await outstanding(conn,exclude_order)+running)*STORAGE_PER_CREDIT


async def storage_availability(conn):
    """Read-only estimate for UI. Reservation is still enforced under the lock on writes.

    Paid credits already reserve their own output; a free job needs an extra slot.
    Count both final PNGs, active jobs and unsatisfied paid commitments.
    """
    stored = await conn.fetchval("SELECT coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)),0) FROM assets")
    reserved = await storage_reserve(conn)
    remaining = max(0, STORAGE_CAP - stored - reserved)
    return {"stored_bytes": int(stored), "reserved_bytes": int(reserved),
            "remaining_bytes": remaining,
            "free_available": stored + reserved + STORAGE_PER_CREDIT <= STORAGE_CAP,
            "paid_available": stored + reserved <= STORAGE_CAP}


async def sale_status(conn, uid, code, exclude_order=None):
    if not (settings.payments_enabled and settings.ai_sales_enabled and paid_daily_limit()):
        return "disabled"
    if code=="sub_vip_monthly":
        if await conn.fetchval("""SELECT 1 FROM ai_grants WHERE user_id=$1 AND kind='vip'
                AND status='active' AND expires_at>now()""",uid):
            return "vip_active"
        if await conn.fetchval("""SELECT 1 FROM orders WHERE user_id=$1 AND product_code=$2 AND status='checkout'
                AND ($3::uuid IS NULL OR order_id<>$3)""",uid,code,exclude_order):
            return "pending"
    used=await conn.fetchval("SELECT count(*) FROM image_attempts")
    # Reserve capacity for all outstanding sold units plus 25% retry headroom.
    liability=await outstanding(conn,exclude_order)+AI_PRODUCTS[code]["units"]
    # Both PNGs are 512x512 RGBA. Reserve a worst-case ~2.1 MiB per undelivered credit.
    stored=await conn.fetchval("SELECT coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)),0) FROM assets")
    if stored+await storage_reserve(conn,exclude_order)+AI_PRODUCTS[code]["units"]*STORAGE_PER_CREDIT > STORAGE_CAP:
        return "storage"
    return "available" if used+(liability*5+3)//4 <= min(300,max(0,settings.image_total_limit)) else "capacity"


async def sales_allowed(conn, uid, code, exclude_order=None):
    return await sale_status(conn,uid,code,exclude_order) == "available"


async def grant_paid_order(conn, row):
    p=AI_PRODUCTS[row["product_code"]]
    await conn.execute("""INSERT INTO ai_grants(order_id,user_id,kind,units_total,units_left,expires_at)
        VALUES($1,$2,$3,$4,$4,now()+make_interval(days=>$5::int)) ON CONFLICT(order_id) DO NOTHING""",
        row["order_id"],row["user_id"],p["kind"],p["units"],p["days"])


async def reserve_grant(conn,uid):
    return await conn.fetchval("""UPDATE ai_grants SET units_left=units_left-1
        WHERE order_id=(SELECT order_id FROM ai_grants WHERE user_id=$1 AND status='active'
            AND expires_at>now() AND units_left>0 ORDER BY expires_at,order_id LIMIT 1 FOR UPDATE)
        RETURNING order_id""",uid)


async def restore_grant(conn, uid, order_id):
    await conn.execute("""UPDATE ai_grants SET units_left=least(units_total,units_left+1)
        WHERE order_id=$1 AND user_id=$2 AND status='active' AND expires_at>now()""",order_id,uid)

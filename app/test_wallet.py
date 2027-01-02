"""Nonredeemable, isolated staging wallets. Never creates Telegram orders."""
import json
import logging
import os
import time
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Response
from pydantic import BaseModel, Field
from redis.exceptions import WatchError
from app.config import settings
from app.ai_quota import AI_PRODUCTS, PAID_USER_DAILY_LIMIT
from app.admin import restriction, is_admin
from app.security import enforce_sliding_window
from app.market import split_sale, CREATOR_PASS_PRICE
from app.economy import BASE_PRICE, PRICE_TIERS, market_price, price_for_listing

STAGING_ID = "cb8b6838-1cb5-4fb4-8b50-192ee7539041"
PRODUCTS = {
    "remove_watermark_35": {"price": 35, "title": "Снятие водяного знака"},
    "bundle_5_hd": {"price": 149, "title": "5 HD-кредитов"},
    "pack_15_hd": {"price": 399, "title": "15 HD-кредитов"},
    "creator_pass_7d": {"price": CREATOR_PASS_PRICE, "title": "Creator Pass — 7 дней"},
    "market_sticker_49": {"price": BASE_PRICE, "title": "Покупка стикера"},
    "use_hd": {"price": 0, "title": "Использование 1 HD-кредита"},
    "use_ai": {"price": 0, "title": "Симуляция 1 AI-попытки"},
    **AI_PRODUCTS,
}

BETA_ACTIVE = "aura:beta:active:v1"
BETA_ALL = "aura:beta:lifetime:v1"
BETA_BALANCE = 3000
BETA_SECONDS = 7 * 86400
BETA_MAX_ACTIVE = 10
BETA_MAX_TOTAL = 20

def sandbox_open():
    return (os.getenv("RAILWAY_ENVIRONMENT_ID") == STAGING_ID
            and not settings.payments_enabled and not settings.market_payments_enabled
            and not settings.ai_sales_enabled)

def enabled(uid):
    """Legacy designated wallet; additional tester access is checked in Redis."""
    return (sandbox_open() and uid > 0 and uid == settings.test_wallet_user_id
            and 0 < settings.test_wallet_initial_balance <= 10000)

async def access_expiry(cache,uid):
    if not sandbox_open() or uid<=0:
        return 0
    expires=await cache.zscore(BETA_ACTIVE,str(uid))
    now,_=await cache.time()
    return int(expires) if expires is not None and expires>now else 0

async def allowed(cache,uid):
    return enabled(uid) or bool(await access_expiry(cache,uid))

# Atomic caps, first seed only, and no extension by repeating an active grant.
GRANT_LUA = """
local now=tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
local uid=ARGV[1]
local existing=redis.call('ZSCORE',KEYS[1],uid)
if existing then return tonumber(existing) end
if redis.call('ZCARD',KEYS[1])>=tonumber(ARGV[2]) then return -1 end
if redis.call('SISMEMBER',KEYS[2],uid)==0 and redis.call('SCARD',KEYS[2])>=tonumber(ARGV[3]) then return -2 end
redis.call('SADD',KEYS[2],uid)
redis.call('SET',KEYS[3],ARGV[5],'NX')
local expires=now+tonumber(ARGV[4])
redis.call('ZADD',KEYS[1],expires,uid)
return expires
"""

def key(uid):
    return f"aura:test-wallet:v1:{uid}"

def seller_sales_key(uid):
    return f"aura:test-seller-sales:v1:{uid}"

def seller_receipt(receipt):
    # No buyer identifier, files, or spendable credits in the seller record.
    return {"listing_id":receipt["listing_id"],"title":receipt["listing_title"],
            "gross_xtr":receipt["amount"],"created_at":receipt["created_at"],**receipt["split"]}

async def seller_sales(cache,uid):
    if not sandbox_open():
        return None
    rows=[json.loads(raw) for raw in await cache.hvals(seller_sales_key(uid))]
    rows.sort(key=lambda r:r["created_at"],reverse=True)
    return {"currency":"T★","simulated":True,"sales":len(rows),
            "gross_xtr":sum(r["gross_xtr"] for r in rows),
            **{k:sum(r[k] for r in rows) for k in ("author_cents","platform_cents","referral_cents","reserve_cents")},
            "items":rows[:30]}

def initial_state(balance=None):
    return {"balance": settings.test_wallet_initial_balance if balance is None else balance, "hd": 0, "pass_expires": 0,
            "unlocked": [], "listings": [], "receipts": []}

async def seed(cache):
    uid = settings.test_wallet_user_id
    if enabled(uid):
        created = await cache.set(key(uid), json.dumps(initial_state()), nx=True)
        raw = await cache.get(key(uid))
        if raw:
            logging.getLogger("aura").warning(
                "AURA_TEST_WALLET initialized=%s balance=%s", bool(created), json.loads(raw)["balance"])

def snapshot(wallet):
    now=int(time.time())
    grants=[g for g in wallet.get("ai_grants",[]) if g["expires"]>now]
    used=sum(r["product_code"]=="use_ai" and r["created_at"]>now-86400 for r in wallet["receipts"])
    return {**wallet, "ai_credits_left":sum(g["left"] for g in grants), "vip_until":max((g["expires"] for g in grants if g["kind"]=="vip"),default=0), "ai_daily_left":max(0,PAID_USER_DAILY_LIMIT-used), "products": PRODUCTS, "currency": "T★", "price_tiers":PRICE_TIERS}

class Purchase(BaseModel):
    product_code: Literal["remove_watermark_35","bundle_5_hd","pack_15_hd",
                          "creator_pass_7d","market_sticker_49","use_hd","use_ai","sub_vip_monthly","ai_pack_10","ai_pack_30","ai_pack_50"]
    request_id: UUID
    asset_id: UUID | None = None
    listing_id: UUID | None = None
    expected_price_xtr: int | None = Field(default=None,ge=0,le=2490)
    demo_sales: Literal[0,10,50,150,500] | None = None

def spend(wallet, body, now, has_ref=False, quoted_price=None, listing_title=None):
    """Pure transition, called within a watched Redis transaction."""
    rid = str(body.request_id)
    for receipt in wallet["receipts"]:
        if receipt["request_id"] == rid:
            if (receipt["product_code"],receipt["asset_id"],receipt["listing_id"],receipt.get("demo_sales"),receipt.get("expected_price_xtr")) != (
                body.product_code, str(body.asset_id) if body.asset_id else None,
                str(body.listing_id) if body.listing_id else None,body.demo_sales,body.expected_price_xtr):
                raise HTTPException(409, "Этот идентификатор уже использован")
            return False
    code = body.product_code
    price = quoted_price if quoted_price is not None else (market_price(body.demo_sales or 0) if code=="market_sticker_49" else PRODUCTS[code]["price"])
    if body.expected_price_xtr is not None and body.expected_price_xtr!=price:
        raise HTTPException(409,"Цена изменилась. Обновите каталог.")
    if len(wallet["receipts"]) >= 500:
        raise HTTPException(409, "Лимит тестовых операций достигнут")
    if wallet["balance"] < price:
        raise HTTPException(402, "Недостаточно тестовых T★")
    if code in ("remove_watermark_35", "use_hd"):
        aid = str(body.asset_id)
        if aid in wallet["unlocked"]:
            raise HTTPException(409, "Этот стикер уже открыт в тестовом кошельке")
        if code == "use_hd":
            if wallet["hd"] < 1:
                raise HTTPException(402, "Нет тестовых HD-кредитов")
            wallet["hd"] -= 1
        wallet["unlocked"].append(aid)
    if code == "bundle_5_hd":
        wallet["hd"] += 5
    if code == "pack_15_hd":
        wallet["hd"] += 15
    if code == "creator_pass_7d":
        wallet["pass_expires"] = max(now, wallet["pass_expires"]) + 7 * 86400
    if code in AI_PRODUCTS:
        p=AI_PRODUCTS[code]
        grants=wallet.setdefault("ai_grants",[])
        if p["kind"]=="vip" and any(g["kind"]=="vip" and g["expires"]>now for g in grants):
            raise HTTPException(409,"Тестовый VIP уже активен")
        grants.append({"kind":p["kind"],"left":p["units"],"expires":now+p["days"]*86400})
        wallet["hd"]+=p["hd"]
    if code == "use_ai":
        if sum(r["product_code"]=="use_ai" and r["created_at"]>now-86400 for r in wallet["receipts"])>=PAID_USER_DAILY_LIMIT:
            raise HTTPException(429,"Дневной тестовый лимит AI исчерпан")
        grants=[g for g in wallet.get("ai_grants",[]) if g["expires"]>now and g["left"]>0]
        if not grants:
            raise HTTPException(402,"Нет тестовых AI-кредитов")
        min(grants,key=lambda g:g["expires"])["left"]-=1
    if code == "market_sticker_49" and body.listing_id:
        listing = str(body.listing_id)
        if listing in wallet["listings"]:
            raise HTTPException(409, "Стикер уже куплен в тестовом режиме")
        wallet["listings"].append(listing)
    wallet["balance"] -= price
    receipt = {"request_id": rid, "product_code": code, "asset_id": str(body.asset_id) if body.asset_id else None,
               "listing_id": str(body.listing_id) if body.listing_id else None,
               "title": PRODUCTS[code]["title"], "amount": price, "created_at": now,
               "balance": wallet["balance"], "demo_sales":body.demo_sales,"expected_price_xtr":body.expected_price_xtr}
    if code == "market_sticker_49":
        if body.listing_id and listing_title is not None:
            receipt["listing_title"] = listing_title
        receipt["split"] = split_sale(price, has_ref)
    wallet["receipts"].append(receipt)
    return True

def install(app, get_user, get_db, get_cache, lock_user):
    async def authorize(conn, uid):
        if not await allowed(get_cache(),uid):
            raise HTTPException(404, "Тестовый кошелёк недоступен")
        if await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1", uid) is not False or await restriction(conn, uid):
            raise HTTPException(403, "Аккаунт ограничен")

    async def read_wallet(uid):
        raw = await get_cache().get(key(uid))
        if raw is None:
            raise HTTPException(503, "Тестовый кошелёк не инициализирован")
        return json.loads(raw)

    async def admin_gate(conn,uid,target):
        if not sandbox_open():
            raise HTTPException(404,"Beta testing is unavailable")
        if not is_admin(uid) or await restriction(conn,uid) or await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
            raise HTTPException(403,"Administrator access required")
        if not 0<target<2**52 or target==uid or is_admin(target) or target==settings.test_wallet_user_id:
            raise HTTPException(403,"Protected tester account")
        if not await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1",target):
            raise HTTPException(404,"User not found")

    class TesterAccess(BaseModel):
        action: Literal["grant","revoke"]

    @app.get("/api/admin/testers/{target}")
    async def tester_status(target:int,uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            await admin_gate(conn,uid,target)
        expires=await access_expiry(get_cache(),target)
        return {"active":bool(expires),"expires_at":expires,"initial_balance":BETA_BALANCE,"max_active":BETA_MAX_ACTIVE}

    @app.post("/api/admin/testers/{target}")
    async def tester_change(target:int,body:TesterAccess,uid=Depends(get_user)):
        await enforce_sliding_window(get_cache(),uid,12,60,"beta-admin")
        async with get_db().acquire() as conn,conn.transaction():
            await admin_gate(conn,uid,target)
            # Same per-user lock as sandbox purchase; revoke cannot race a debit.
            await lock_user(conn,target)
            await admin_gate(conn,uid,target)
            if body.action=="revoke":
                await get_cache().zrem(BETA_ACTIVE,str(target))
                return {"active":False,"expires_at":0}
            if await restriction(conn,target) or await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",target) is not False:
                raise HTTPException(403,"Account restricted")
            expires=int(await get_cache().eval(GRANT_LUA,3,BETA_ACTIVE,BETA_ALL,key(target),str(target),
                BETA_MAX_ACTIVE,BETA_MAX_TOTAL,BETA_SECONDS,json.dumps(initial_state(BETA_BALANCE))))
            if expires<0:
                raise HTTPException(429,"Beta tester capacity reached")
            return {"active":True,"expires_at":expires}

    @app.get("/api/test-wallet")
    async def get_wallet(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            await authorize(conn, uid)
        return snapshot(await read_wallet(uid))

    @app.post("/api/test-wallet/purchase")
    async def purchase(body: Purchase, uid=Depends(get_user)):
        code = body.product_code
        if (code in ("remove_watermark_35","use_hd")) != bool(body.asset_id) or (body.listing_id and code != "market_sticker_49") or (body.demo_sales is not None and (code!="market_sticker_49" or body.listing_id)) or (body.listing_id and body.expected_price_xtr is None):
            raise HTTPException(400, "Некорректный тестовый товар")
        async with get_db().acquire() as conn, conn.transaction():
            await lock_user(conn,uid)
            await authorize(conn,uid)
            if body.asset_id and not await conn.fetchval(
                "SELECT 1 FROM assets WHERE asset_id=$1 AND owner_id=$2 AND is_watermarked AND clean_png IS NOT NULL",
                body.asset_id,uid):
                raise HTTPException(404,"Стикер не найден")
            if code not in {"use_hd","use_ai"} and not await conn.fetchval(
                """SELECT 1 FROM products WHERE product_code=$1 AND is_active
                    AND (price_xtr=$2 OR product_code IN ('creator_pass_7d','market_sticker_49'))""",code,PRODUCTS[code]["price"]):
                raise HTTPException(409,"Цена тестового товара изменилась")
            has_ref = False
            quoted_price=None
            listing_title=None
            seller=None
            if body.listing_id:
                listing = await conn.fetchrow("""SELECT s.owner_id,s.title FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
                    WHERE s.submission_id=$1 AND s.status='approved' AND s.owner_id<>$2 AND s.published_at IS NOT NULL
                    AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)""",body.listing_id,uid)
                if not listing:
                    raise HTTPException(404,"Товар недоступен")
                seller=listing["owner_id"]
                listing_title=listing["title"]
                quoted_price=await price_for_listing(conn,body.listing_id)
                has_ref = bool(await conn.fetchval("""SELECT r.telegram_id FROM users u JOIN users r ON r.telegram_id=u.referrer_id
                    WHERE u.telegram_id=$1 AND NOT r.is_frozen AND r.telegram_id<>$2
                    AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=r.telegram_id)""",uid,seller))
            cache = get_cache()
            for _ in range(5):
                try:
                    async with cache.pipeline(transaction=True) as tx:
                        await tx.watch(key(uid))
                        raw = await tx.get(key(uid))
                        if not raw:
                            raise HTTPException(503,"Тестовый кошелёк не инициализирован")
                        wallet=json.loads(raw)
                        if not spend(wallet, body, int(time.time()), has_ref,quoted_price,listing_title):
                            return snapshot(wallet)
                        tx.multi()
                        tx.set(key(uid),json.dumps(wallet))
                        if seller is not None:
                            # Same Redis transaction as the debit. No separate credit or replay gap.
                            tx.hset(seller_sales_key(seller),f"{uid}:{body.request_id}",
                                    json.dumps(seller_receipt(wallet["receipts"][-1])))
                        await tx.execute()
                        return snapshot(wallet)
                except WatchError:
                    continue
            raise HTTPException(409,"Повторите запрос")

    @app.get("/api/test-wallet/assets/{asset_id}/image")
    async def test_image(asset_id: UUID,uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            await authorize(conn,uid)
            if str(asset_id) not in (await read_wallet(uid))["unlocked"]:
                raise HTTPException(403,"Тестовый HD не открыт")
            png=await conn.fetchval("SELECT clean_png FROM assets WHERE asset_id=$1 AND owner_id=$2",asset_id,uid)
            if not png:
                raise HTTPException(404,"Стикер не найден")
            return Response(bytes(png), media_type="image/png")

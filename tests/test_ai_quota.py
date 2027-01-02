import os
from io import BytesIO
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from app import main
from app.ai_quota import AI_PRODUCTS
from app.test_wallet import Purchase, initial_state, spend
from app.images import prepare_sticker
from tests.test_security import signed_init,TOKEN


def test_catalog_economics_and_sandbox(monkeypatch):
    monkeypatch.setattr(main.settings,"test_wallet_initial_balance",5000)
    w=initial_state()
    vip=Purchase(product_code="sub_vip_monthly",request_id=uuid4())
    assert spend(w,vip,100) and not spend(w,vip,100)
    assert w["balance"]==4151 and w["hd"]==45
    assert w["ai_grants"][0]["left"]==60
    with pytest.raises(HTTPException):
        spend(w,Purchase(product_code="sub_vip_monthly",request_id=uuid4()),100)
    spend(w,Purchase(product_code="ai_pack_50",request_id=uuid4()),101)
    assert w["balance"]==3952 and w["ai_grants"][1]["left"]==50
    for i in range(10):
        spend(w,Purchase(product_code="use_ai",request_id=uuid4()),102+i)
    assert w["ai_grants"][0]["left"]==50 and w["ai_grants"][1]["left"]==50
    with pytest.raises(HTTPException) as err:
        spend(w,Purchase(product_code="use_ai",request_id=uuid4()),120)
    assert err.value.status_code==429
    spend(w,Purchase(product_code="use_ai",request_id=uuid4()),100+31*86400)
    assert w["ai_grants"][1]["left"]==49
    with pytest.raises(HTTPException) as err:
        spend(w,Purchase(product_code="use_ai",request_id=uuid4()),100+91*86400)
    assert err.value.status_code==402
    for p in AI_PRODUCTS.values():
        # Planning margin after 13% referral + 10% reserve and $0.01 per AI.
        assert p["price"]*.013*.77-p["units"]*.01>0


@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires isolated integration services")
def test_real_grants_only_from_mocked_confirmed_payment(monkeypatch):
    uid=8930123456
    for k,v in {"bot_token":TOKEN,"telegram_webhook_secret":"test-ai-quota-secret-123456789012345",
                "payments_enabled":True,"ai_sales_enabled":True,"image_generation_enabled":True,
                "cloudflare_account_id":"0"*32,"cloudflare_api_token":"fake","image_daily_global_limit":0,
                "image_paid_daily_limit":15,"image_total_limit":300}.items():
        monkeypatch.setattr(main.settings,k,v)
    b=BytesIO()
    Image.new("RGBA",(32,32),(0,255,0,255)).save(b,format="PNG")
    raw=prepare_sticker(b.getvalue())
    calls=[]
    async def mock_tg(method,payload,timeout=5):
        calls.append((method,payload))
        return "https://t.me/$mock" if method=="createInvoiceLink" else True
    async def gen(*args):
        return raw
    monkeypatch.setattr(main,"tg_call",mock_tg)
    monkeypatch.setattr(main,"generate_image",gen)
    wh={"X-Telegram-Bot-Api-Secret-Token":main.settings.telegram_webhook_secret}
    with TestClient(main.app) as c:
        auth={"Authorization":"Bearer "+c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)}).json()["access_token"]}
        def me():
            return c.get("/api/me",headers=auth).json()
        assert me()["user"]["ai_credits_left"]==0
        quotes=c.get("/api/billing/ai-plans",headers=auth)
        assert quotes.status_code==200 and quotes.json()["daily_limit"]==10
        assert quotes.json()["products"]["ai_pack_10"]["price"]==49
        assert c.get("/api/billing/ai-plans").status_code==401
        assert c.post("/api/studio/generate",json={"prompt":"cat","consent":True,"use_paid":True},headers=auth).status_code==402
        monkeypatch.setattr(main.settings,"ai_sales_enabled",False)
        closed=c.get("/api/billing/ai-plans",headers=auth).json()
        assert not closed["payments_enabled"] and all(p["status"]=="disabled" for p in closed["products"].values())
        assert not calls,"Read-only pricing must never call Telegram"
        assert c.post("/api/billing/create-invoice",json={"product_code":"sub_vip_monthly"},headers=auth).status_code==503
        monkeypatch.setattr(main.settings,"ai_sales_enabled",True)
        assert c.post("/api/billing/create-invoice",json={"product_code":"ai_pack_10","expected_price_xtr":1},headers=auth).status_code==409
        assert not calls
        inv=c.post("/api/billing/create-invoice",json={"product_code":"sub_vip_monthly"},headers=auth)
        assert inv.status_code==200,inv.text
        oid=inv.json()["order_id"]
        assert me()["user"]["ai_credits_left"]==0
        q={"id":"ai-checkout","from":{"id":uid},"currency":"XTR","total_amount":849,"invoice_payload":oid}
        c.post("/api/tg/webhook",json={"update_id":8930100001,"pre_checkout_query":q},headers=wh)
        assert calls[-1][1]["ok"]
        pay={"currency":"XTR","total_amount":849,"invoice_payload":oid,"telegram_payment_charge_id":"ci-ai-quota"}
        event={"update_id":8930100002,"message":{"from":{"id":uid},"successful_payment":pay}}
        for _ in range(2):
            assert c.post("/api/tg/webhook",json=event,headers=wh).status_code==200
        assert me()["user"]["ai_credits_left"]==60 and me()["user"]["clean_credits"]==45
        assert c.get("/api/billing/ai-plans",headers=auth).json()["products"]["sub_vip_monthly"]["status"]=="vip_active"
        assert not me()["features"]["generation_available"] and me()["features"]["ai_paid_available"]
        assert c.post("/api/billing/create-invoice",json={"product_code":"sub_vip_monthly"},headers=auth).status_code==409
        assert c.post("/api/studio/generate",json={"prompt":"cat","consent":True,"use_paid":True},headers=auth).status_code==200
        assert me()["user"]["ai_credits_left"]==59 and me()["user"]["free_quota_left"]==1
        async def fail(*args):
            raise RuntimeError("mock provider failure")
        monkeypatch.setattr(main,"generate_image",fail)
        assert c.post("/api/studio/generate",json={"prompt":"cat","consent":True,"use_paid":True},headers=auth).status_code==502
        assert me()["user"]["ai_credits_left"]==59
        assert c.post("/api/tg/webhook",json={"update_id":8930100003,"message":{"refunded_payment":pay}},headers=wh).status_code==200
        assert me()["user"]["ai_credits_left"]==0 and me()["user"]["clean_credits"]==0
        # Other tests use the shared isolated CI DB; do not leave today's paid slots behind.
        async def cleanup():
            async with main.db.acquire() as conn:
                await conn.execute("DELETE FROM image_attempts WHERE owner_id=$1",uid)
        c.portal.call(cleanup)


def test_storage_headroom_distinguishes_reserved_paid_and_free(monkeypatch):
    import asyncio
    from app import ai_quota
    class Conn:
        async def fetchval(self, query):
            assert 'octet_length' in query
            return ai_quota.STORAGE_CAP-ai_quota.STORAGE_PER_CREDIT
    async def reserve(conn):
        return ai_quota.STORAGE_PER_CREDIT
    monkeypatch.setattr(ai_quota,'storage_reserve',reserve)
    r=asyncio.run(ai_quota.storage_availability(Conn()))
    assert r['remaining_bytes']==0 and r['paid_available'] and not r['free_available']
    async def excessive(conn):
        return ai_quota.STORAGE_PER_CREDIT+1
    monkeypatch.setattr(ai_quota,'storage_reserve',excessive)
    assert not asyncio.run(ai_quota.storage_availability(Conn()))['paid_available']

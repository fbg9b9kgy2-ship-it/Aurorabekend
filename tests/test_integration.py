"""Requires a fresh Postgres DB with migrated schema + Redis; no real Stars."""
import asyncio
import os
import json
from uuid import UUID
from io import BytesIO
import pytest
from PIL import Image
from fastapi.testclient import TestClient
from app import main
from app.images import prepare_sticker
from tests.test_security import signed_init,TOKEN

pytestmark=pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"), reason="Requires fresh integration services")
def test_payment_and_refund(monkeypatch):
    settings=main.settings
    monkeypatch.setattr(settings,"bot_token",TOKEN)
    monkeypatch.setattr(settings,"telegram_webhook_secret","test-secret-123456789012345678901234567890")
    monkeypatch.setattr(settings,"image_generation_enabled",True)
    monkeypatch.setattr(settings,"cloudflare_api_token","fake-test-key")
    monkeypatch.setattr(settings,"cloudflare_account_id","0"*32)
    monkeypatch.setattr(settings,"payments_enabled",True)
    b=BytesIO()
    Image.new("RGBA",(32,32),(0,255,0,255)).save(b,format="PNG")
    pngs=prepare_sticker(b.getvalue())
    calls=[]
    sent=[]
    async def send(uid, webp):
        sent.append((uid,webp))
    monkeypatch.setattr(main,"send_sticker_to_chat",send)
    async def fake_tg(method,payload,timeout=5):
        calls.append((method,payload))
        return "https://t.me/$fake" if method=="createInvoiceLink" else True
    async def generate(*args):
        return pngs
    monkeypatch.setattr(main,"tg_call",fake_tg)
    monkeypatch.setattr(main,"generate_image",generate)
    wh={"X-Telegram-Bot-Api-Secret-Token":settings.telegram_webhook_secret}
    with TestClient(main.app) as c:
        raw=signed_init()
        session=c.post("/api/auth/session",json={"init_data":raw})
        assert session.status_code==200,session.text
        assert c.post("/api/auth/session",json={"init_data":raw}).status_code==409
        auth={"Authorization":"Bearer "+session.json()["access_token"]}
        gen=c.post("/api/studio/generate",json={"prompt":"cat"},headers=auth)
        assert gen.status_code==200,gen.text
        aid=gen.json()["asset"]["asset_id"]
        url=f"/api/assets/{aid}/image"
        assert c.get(url,headers=auth).content==pngs[1]
        assert c.get(url).status_code==401
        other=c.post("/api/auth/session",json={"init_data":signed_init(uid=456)}).json()
        other_auth={"Authorization":"Bearer "+other["access_token"]}
        assert c.get(url,headers=other_auth).status_code==404
        send_url="/api/assets/"+aid+"/send"
        assert c.post(send_url,headers=other_auth,json={}).status_code==404
        assert c.post(send_url,headers=auth,json={"chat_id":456}).status_code==200
        assert sent[-1]==(123,main.telegram_sticker(pngs[1]))
        assert c.post("/api/studio/generate",json={"prompt":"cat"},headers=auth).status_code==403
        assert c.post("/api/billing/create-invoice",json={"product_code":"raid_boost"},headers=auth).status_code==400
        inv=c.post("/api/billing/create-invoice",json={"product_code":"remove_watermark_35","asset_id":aid},headers=auth)
        assert inv.status_code==200,inv.text
        oid=inv.json()["order_id"]
        assert calls[-1][1]["currency"]=="XTR"
        assert calls[-1][1]["prices"][0]["amount"]==35
        q={"id":"q1","from":{"id":123},"currency":"XTR","total_amount":35,"invoice_payload":oid}
        assert c.post("/api/tg/webhook",json={"update_id":1,"pre_checkout_query":q},headers=wh).status_code==200
        assert calls[-1][1]["ok"] is True
        assert c.get(url,headers=auth).content==pngs[1]
        q["id"]="q2"
        c.post("/api/tg/webhook",json={"update_id":2,"pre_checkout_query":q},headers=wh)
        assert calls[-1][1]["ok"] is False
        payment={"currency":"XTR","total_amount":35,"invoice_payload":oid,"telegram_payment_charge_id":"test-charge"}
        event={"update_id":3,"message":{"from":{"id":123},"successful_payment":payment}}
        assert c.post("/api/tg/webhook",json=event).status_code==403
        assert c.post("/api/tg/webhook",json=event,headers=wh).status_code==200
        assert c.post("/api/tg/webhook",json=event,headers=wh).status_code==200
        assert c.get(url,headers=auth).content==pngs[0]
        assert c.post(send_url,headers=auth,json={}).status_code==200
        assert sent[-1]==(123,main.telegram_sticker(pngs[0]))
        assert c.get("/api/orders/"+oid,headers=auth).json()["status"]=="paid"
        refund={"update_id":4,"message":{"refunded_payment":payment}}
        assert c.post("/api/tg/webhook",json=refund,headers=wh).status_code==200
        assert c.post("/api/tg/webhook",json=refund,headers=wh).status_code==200
        assert c.get(url,headers=auth).content==pngs[1]
        assert c.get("/api/orders/"+oid,headers=auth).json()["status"]=="refunded"
        inv=c.post("/api/billing/create-invoice",json={"product_code":"bundle_5_hd"},headers=auth)
        assert inv.status_code==200,inv.text
        boid=inv.json()["order_id"]
        again=c.post("/api/billing/create-invoice",json={"product_code":"bundle_5_hd"},headers=auth)
        assert again.status_code==200 and again.json()["order_id"]==boid
        q={"id":"bundle","from":{"id":123},"currency":"XTR","total_amount":149,"invoice_payload":boid}
        c.post("/api/tg/webhook",json={"update_id":5,"pre_checkout_query":q},headers=wh)
        assert calls[-1][1]["ok"] is True
        bp={"currency":"XTR","total_amount":149,"invoice_payload":boid,"telegram_payment_charge_id":"bundle-charge"}
        be={"update_id":6,"message":{"from":{"id":123},"successful_payment":bp}}
        assert c.post("/api/tg/webhook",json=be,headers=wh).status_code==200
        # Same charge with new update ID still must not duplicate credits.
        assert c.post("/api/tg/webhook",json=be|{"update_id":7},headers=wh).status_code==200
        assert c.get("/api/me",headers=auth).json()["user"]["clean_credits"]==5
        assert c.post("/api/assets/"+aid+"/unlock",headers=auth).status_code==200
        assert c.get("/api/me",headers=auth).json()["user"]["clean_credits"]==4
        assert c.get(url,headers=auth).content==pngs[0]
        bre={"update_id":8,"message":{"refunded_payment":bp}}
        assert c.post("/api/tg/webhook",json=bre,headers=wh).status_code==200
        user=c.get("/api/me",headers=auth).json()["user"]
        assert user["clean_credits"]==0 and user["is_frozen"] and user["debt_credits"]==1
        assert c.get(url,headers=auth).content==pngs[1]
        assert c.post(send_url,headers=auth,json={}).status_code==200
        assert sent[-1]==(123,main.telegram_sticker(pngs[1]))

def test_durable_generation_budget(monkeypatch):
    settings = main.settings
    monkeypatch.setattr(settings, "bot_token", TOKEN)
    monkeypatch.setattr(settings, "image_generation_enabled", True)
    monkeypatch.setattr(settings, "cloudflare_account_id", "0"*32)
    monkeypatch.setattr(settings, "cloudflare_api_token", "test")
    monkeypatch.setattr(settings, "image_daily_global_limit", 5)
    monkeypatch.setattr(settings, "image_total_limit", 2)
    attempts = []
    async def fail(*args):
        attempts.append(args)
        raise RuntimeError("synthetic provider failure")
    monkeypatch.setattr(main, "generate_image", fail)
    with TestClient(main.app) as c:
        # Integration DB is fresh; previous test may have reserved one slot.
        async def reset_attempts():
            async with main.db.acquire() as conn:
                await conn.execute("DELETE FROM image_attempts")
        c.portal.call(reset_attempts)
        def login(uid):
            session = c.post("/api/auth/session", json={"init_data": signed_init(uid=uid)})
            assert session.status_code == 200, session.text
            return {"Authorization": "Bearer "+session.json()["access_token"]}
        auth = login(789)
        assert c.post("/api/studio/generate", json={"prompt":"cat"}, headers=auth).status_code == 502
        assert c.get("/api/me", headers=auth).json()["user"]["free_quota_left"] == 1
        # Explicitly simulate loss of Redis rate-counter state, keeping session intact.
        async def remove_rate_keys():
            keys = await main.cache.keys("rl:*")
            if keys:
                await main.cache.delete(*keys)
        c.portal.call(remove_rate_keys)
        assert c.post("/api/studio/generate",json={"prompt":"cat"},headers=auth).status_code==502
        auth2 = login(790)
        assert c.post("/api/studio/generate",json={"prompt":"cat"},headers=auth2).status_code==429
        assert c.get("/api/me", headers=auth2).json()["user"]["free_quota_left"]==1
        assert len(attempts)==2
        assert not c.get("/api/me",headers=auth2).json()["features"]["generation_available"]
        # Chunked bodies must be bounded on actual bytes, regardless of headers.
        assert c.post("/api/auth/session",content=iter([b"x"*40000,b"y"*40000])).status_code==413
        assert c.post("/api/auth/session",json={"init_data":"invalid"}).status_code==401


def test_unmatched_payment_refund_reconciliation(monkeypatch):
    from uuid import uuid4
    from datetime import datetime
    monkeypatch.setattr(main.settings,"telegram_webhook_secret","test-refund-only")
    wh={"X-Telegram-Bot-Api-Secret-Token":main.settings.telegram_webhook_secret}
    payment={"currency":"XTR","total_amount":29,"invoice_payload":str(uuid4()),
             "telegram_payment_charge_id":"qa-unmatched-refund"}
    with TestClient(main.app) as c:
        def event(update_id,kind,data):
            return c.post("/api/tg/webhook",headers=wh,json={"update_id":update_id,
                "message":{"from":{"id":123},""+kind:data}})
        async def timestamp():
            async with main.db.acquire() as conn:
                return await conn.fetchval("SELECT refunded_at FROM payment_exceptions WHERE charge_id=$1",
                                           payment["telegram_payment_charge_id"])
        assert event(987000,"successful_payment",payment).status_code==200
        assert c.portal.call(timestamp) is None
        assert event(987001,"refunded_payment",payment|{"total_amount":30}).status_code==400
        assert c.portal.call(timestamp) is None
        assert event(987001,"refunded_payment",payment).status_code==200
        first=c.portal.call(timestamp)
        assert isinstance(first,datetime)
        assert event(987001,"refunded_payment",payment).status_code==200
        assert event(987002,"refunded_payment",payment).status_code==200
        assert c.portal.call(timestamp)==first


def test_payment_reconciliation_is_private_and_read_only(monkeypatch):
    from uuid import uuid4
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"aura_admin_ids","989001")
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    old,fresh,paid=uuid4(),uuid4(),uuid4()
    with TestClient(main.app) as c:
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        admin,user=auth(989001),auth(989002)
        async def seed():
            async with main.db.acquire() as conn:
                for oid,status,age in ((old,"checkout",2),(fresh,"checkout",0),(paid,"paid",3)):
                    await conn.execute("""INSERT INTO orders(order_id,user_id,product_code,expected_xtr,status,created_at)
                        VALUES($1,989002,'bundle_5_hd',149,$2,now()-$3*interval '1 hour')""",oid,status,age)
                await conn.execute("""INSERT INTO payment_exceptions(charge_id,order_id,payer_id,amount_xtr,reason,refunded_at)
                    VALUES('qa-open', $1,989002,29,'fixture',NULL),('qa-closed',$2,989002,29,'fixture',now())""",uuid4(),uuid4())
        c.portal.call(seed)
        path="/api/admin/payment-reconciliation"
        assert c.get(path).status_code==401
        assert c.get(path,headers=user).status_code==403
        assert c.get(path+"?kind=invalid",headers=admin).status_code==422
        r=c.get(path+"?kind=checkout",headers=admin)
        assert r.status_code==200,r.text
        assert r.json()["read_only"] and r.json()["manual_reconciliation_required"]
        items=r.json()["items"]
        assert str(old) in {x["order_id"] for x in items}
        assert str(fresh) not in {x["order_id"] for x in items}
        assert str(paid) not in {x["order_id"] for x in items}
        assert all("user_id" not in x and "telegram_id" not in x for x in items)
        r=c.get(path+"?kind=exception",headers=admin)
        assert r.status_code==200,r.text
        assert "qa-open" in {x["charge_id"] for x in r.json()["items"]}
        assert "qa-closed" not in {x["charge_id"] for x in r.json()["items"]}
        assert all("payer_id" not in x for x in r.json()["items"])
        async def confirm():
            async with main.db.acquire() as conn:
                return await conn.fetchval("SELECT status FROM orders WHERE order_id=$1",old)
        assert c.portal.call(confirm)=="checkout"
        assert c.post(path,headers=admin,json={}).status_code==405
        # Keep the test suite's shared fixture database isolated from later cases.
        async def clean():
            async with main.db.acquire() as conn:
                await conn.execute("DELETE FROM orders WHERE order_id=ANY($1::uuid[])",[old,fresh,paid])
                await conn.execute("DELETE FROM payment_exceptions WHERE charge_id IN ('qa-open','qa-closed')")
        c.portal.call(clean)

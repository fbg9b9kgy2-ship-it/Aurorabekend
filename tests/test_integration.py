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
        gen=c.post("/api/studio/generate",json={"prompt":"cat","consent":True},headers=auth)
        assert gen.status_code==200,gen.text
        aid=gen.json()["asset"]["asset_id"]
        url=f"/api/assets/{aid}/image"
        assert c.get(url,headers=auth).content==pngs[1]
        assert c.get(url).status_code==401
        other=c.post("/api/auth/session",json={"init_data":signed_init(uid=456)}).json()
        other_auth={"Authorization":"Bearer "+other["access_token"]}
        assert c.get(url,headers=other_auth).status_code==404
        assert c.get(url+"?thumbnail=true",headers=other_auth).status_code==404
        assert c.post("/api/assets/"+aid+"/unlock",headers=other_auth).status_code==404
        assert c.post("/api/assets/"+aid+"/unlock",headers=auth).status_code==402
        assert c.get(url,headers=auth).content==pngs[1]
        send_url="/api/assets/"+aid+"/send"
        assert c.post(send_url,headers=other_auth,json={}).status_code==404
        assert c.post(send_url,headers=auth,json={"chat_id":456}).status_code==200
        assert sent[-1]==(123,main.telegram_sticker(pngs[1]))
        assert c.post("/api/studio/generate",json={"prompt":"cat","consent":True},headers=auth).status_code==403
        assert c.post("/api/billing/create-invoice",json={"product_code":"raid_boost"},headers=auth).status_code==400
        inv=c.post("/api/billing/create-invoice",json={"product_code":"remove_watermark_35","asset_id":aid},headers=auth)
        assert inv.status_code==200,inv.text
        oid=inv.json()["order_id"]
        assert calls[-1][1]["currency"]=="XTR"
        assert calls[-1][1]["prices"][0]["amount"]==35
        q={"id":"q1","from":{"id":123},"currency":"XTR","total_amount":35,"invoice_payload":oid}
        assert c.post("/api/tg/webhook",json={"update_id":1,"pre_checkout_query":q},headers=wh).status_code==200
        assert calls[-1][1]["ok"] is True
        async def checkout_stamp():
            async with main.db.acquire() as conn:
                return await conn.fetchval("SELECT checkout_at FROM orders WHERE order_id=$1",UUID(oid))
        started=c.portal.call(checkout_stamp)
        assert started is not None
        assert c.post("/api/tg/webhook",json={"update_id":101001,"pre_checkout_query":q},headers=wh).status_code==200
        assert calls[-1][1]["ok"] is True and c.portal.call(checkout_stamp)==started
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
        assert c.post("/api/studio/generate", json={"prompt":"cat","consent":True}, headers=auth).status_code == 502
        assert c.get("/api/me", headers=auth).json()["user"]["free_quota_left"] == 1
        # Explicitly simulate loss of Redis rate-counter state, keeping session intact.
        async def remove_rate_keys():
            keys = await main.cache.keys("rl:*")
            if keys:
                await main.cache.delete(*keys)
        c.portal.call(remove_rate_keys)
        assert c.post("/api/studio/generate",json={"prompt":"cat","consent":True},headers=auth).status_code==502
        auth2 = login(790)
        assert c.post("/api/studio/generate",json={"prompt":"cat","consent":True},headers=auth2).status_code==429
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
    old,fresh,paid,legacy,pending,linked_pending=tuple(uuid4() for _ in range(6))
    with TestClient(main.app) as c:
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        admin,user=auth(989001),auth(989002)
        async def seed():
            async with main.db.acquire() as conn:
                for oid,status,age,checkout in ((old,"checkout",3,2),(fresh,"checkout",3,0),(paid,"paid",3,None),
                                                (legacy,"checkout",2,None),(pending,"pending",1,None),(linked_pending,"pending",1,None)):
                    await conn.execute("""INSERT INTO orders(order_id,user_id,product_code,expected_xtr,status,created_at,checkout_at)
                        VALUES($1,989002,'bundle_5_hd',149,$2,now()-$3*interval '1 hour',now()-$4::int*interval '1 hour')""",oid,status,age,checkout)
                await conn.execute("UPDATE orders SET invoice_url='https://t.me/BOT_fixture' WHERE order_id=$1",linked_pending)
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
        assert str(legacy) in {x["order_id"] for x in items}
        assert next(x for x in items if x["order_id"]==str(legacy))["checkout_at"] is None
        assert str(fresh) not in {x["order_id"] for x in items}
        assert str(paid) not in {x["order_id"] for x in items}
        assert all("user_id" not in x and "telegram_id" not in x for x in items)
        r=c.get(path+"?kind=pending",headers=admin)
        assert r.status_code==200,r.text
        items={x["order_id"]:x for x in r.json()["items"]}
        assert items[str(pending)]["invoice_ready"] is False and items[str(linked_pending)]["invoice_ready"] is True
        assert all("invoice_url" not in x and "user_id" not in x for x in items.values())
        assert c.get(path+"?kind=pending",headers=user).status_code==403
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
        async def freeze(value):
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE users SET is_frozen=$1 WHERE telegram_id=989001",value)
        c.portal.call(freeze,True)
        assert c.get(path+"?kind=pending",headers=admin).status_code==403
        c.portal.call(freeze,False)
        from app.test_wallet import STAGING_ID
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
        monkeypatch.setattr(main.settings,"market_payments_enabled",False)
        monkeypatch.setattr(main.settings,"ai_sales_enabled",False)
        ready=c.get("/api/admin/launch-readiness",headers=admin).json()
        assert ready["flags"]["beta_sandbox"] is True and ready["manual_launch_review_required"] is True
        assert ready["counts"]["pending_stale"]>=2 and ready["counts"]["pending_without_link"]>=1
        monkeypatch.setattr(main.settings,"ai_sales_enabled",True)
        assert c.get("/api/admin/launch-readiness",headers=admin).json()["flags"]["beta_sandbox"] is False
        # Keep the test suite's shared fixture database isolated from later cases.
        async def clean():
            async with main.db.acquire() as conn:
                await conn.execute("DELETE FROM orders WHERE order_id=ANY($1::uuid[])",[old,fresh,paid,legacy,pending,linked_pending])
                await conn.execute("DELETE FROM payment_exceptions WHERE charge_id IN ('qa-open','qa-closed')")
        c.portal.call(clean)

def test_charge_exception_is_terminal_and_concurrent_receipts(monkeypatch):
    from uuid import uuid4
    from concurrent.futures import ThreadPoolExecutor
    from collections import Counter
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"telegram_webhook_secret","BOT-fixture-payment-secret")
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    wh={"X-Telegram-Bot-Api-Secret-Token":main.settings.telegram_webhook_secret}
    users=[989101,989102]
    with TestClient(main.app) as c:
        async def seed():
            async with main.db.acquire() as conn,conn.transaction():
                for uid in users:
                    await conn.execute("INSERT INTO users(telegram_id,username) VALUES($1,$2)",uid,f"BOT_payment_{uid}")
                ids=[]
                for uid,status in ((users[0],"pending"),(users[0],"checkout"),(users[1],"checkout"),(users[0],"checkout")):
                    ids.append(await conn.fetchval("""INSERT INTO orders(user_id,product_code,expected_xtr,credits_granted,status)
                        VALUES($1,'bundle_5_hd',149,5,$2) RETURNING order_id""",uid,status))
                return ids
        early,a,b,reordered=c.portal.call(seed)
        def payment(oid,charge):
            return {"invoice_payload":str(oid),"telegram_payment_charge_id":charge,"total_amount":149,"currency":"XTR"}
        def event(n,kind,pay,uid=users[0]):
            return c.post("/api/tg/webhook",headers=wh,json={"update_id":9891000+n,"message":{"from":{"id":uid},kind:pay}})
        first=payment(early,"BOT-exception-terminal")
        # Initially no accepted checkout. Refund is reconciled against the exception.
        assert event(0,"successful_payment",first).status_code==200
        assert event(1,"refunded_payment",first).status_code==200
        async def checkout():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE orders SET status='checkout',checkout_at=now() WHERE order_id=$1",early)
        c.portal.call(checkout)
        assert event(2,"successful_payment",first).status_code==200
        # An opaque legacy invoice payload is retained for exact refund matching.
        opaque=payment("BOT-opaque-payload","BOT-opaque-charge")
        assert event(3,"successful_payment",opaque).status_code==200
        assert event(4,"refunded_payment",opaque|{"invoice_payload":"wrong"}).status_code==400
        assert event(4,"refunded_payment",opaque).status_code==200
        foreign=payment("BOT-other-currency","BOT-currency-charge")|{"currency":"USD"}
        assert event(8,"successful_payment",foreign).status_code==200
        assert event(9,"refunded_payment",foreign|{"currency":"XTR"}).status_code==400
        assert event(9,"refunded_payment",foreign).status_code==200
        assert event(5,"successful_payment",first|{"total_amount":True}).status_code==400
        assert event(5,"successful_payment",first|{"telegram_payment_charge_id":""}).status_code==400
        assert event(5,"successful_payment",first|{"invoice_payload":"\x00"}).status_code==400
        # A refund arriving first must remain retryable, not be deduplicated.
        late=payment(reordered,"BOT-reordered-charge")
        assert event(6,"refunded_payment",late).status_code==503
        assert event(7,"successful_payment",late).status_code==200
        assert event(6,"refunded_payment",late).status_code==200
        # One charge, different payers and valid orders: only one can receive value.
        def race(i):
            uid=users[i%2]
            return event(10+i,"successful_payment",payment((a,b)[i%2],"BOT-race-charge"),uid).status_code
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert list(pool.map(race,range(16)))==[200]*16
        async def verify():
            async with main.db.acquire() as conn:
                assert await conn.fetchval("SELECT status FROM orders WHERE order_id=$1",early)=="checkout"
                assert await conn.fetchval("SELECT count(*) FROM wallet_ledger WHERE idempotency_key='pay:BOT-exception-terminal'")==0
                assert await conn.fetchval("SELECT refunded_at IS NOT NULL FROM payment_exceptions WHERE charge_id='BOT-exception-terminal'")
                assert await conn.fetchval("SELECT refunded_at IS NOT NULL FROM payment_exceptions WHERE charge_id='BOT-opaque-charge'")
                assert await conn.fetchval("SELECT count(*) FROM webhook_events WHERE event_type='payment_charge_conflict' AND update_id BETWEEN 9891010 AND 9891025")==8
                assert await conn.fetchval("SELECT count(*) FROM wallet_ledger WHERE idempotency_key='pay:BOT-race-charge'")==1
                assert await conn.fetchval("SELECT sum(clean_credits) FROM users WHERE telegram_id=ANY($1::bigint[])",users)==5
                row=await conn.fetchrow("SELECT order_id,user_id FROM orders WHERE telegram_payment_charge_id='BOT-race-charge'")
                return row["order_id"],row["user_id"]
        oid,uid=c.portal.call(verify)
        def refund(i):
            return event(30+i,"refunded_payment",payment(oid,"BOT-race-charge"),uid).status_code
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert Counter(pool.map(refund,range(16)))=={200:16}
        async def final():
            async with main.db.acquire() as conn:
                assert await conn.fetchval("SELECT count(*) FROM wallet_ledger WHERE idempotency_key='refund:BOT-race-charge'")==1
                assert await conn.fetchval("SELECT sum(clean_credits) FROM users WHERE telegram_id=ANY($1::bigint[])",users)==0
                assert await conn.fetchval("SELECT status FROM orders WHERE order_id=$1",oid)=="refunded"
        c.portal.call(final)

def test_cancel_during_invoice_creation(monkeypatch):
    # Local mock of Telegram returning a link after a concurrent cancellation.
    for k,v in {"bot_token":TOKEN,"telegram_webhook_secret":"BOT-fixture-invoice-cancel-secret-123456",
                "payments_enabled":True,"image_generation_enabled":True,
                "cloudflare_account_id":"0"*32,"cloudflare_api_token":"BOT-test-only"}.items():
        monkeypatch.setattr(main.settings,k,v)
    ids=[]
    async def fake_tg(method,payload,timeout=5):
        assert method=="createInvoiceLink"
        oid=UUID(payload["payload"])
        ids.append(oid)
        async with main.db.acquire() as conn:
            await conn.execute("UPDATE orders SET status='expired' WHERE order_id=$1 AND status='pending'",oid)
        return "https://t.me/BOT_expired_invoice"
    monkeypatch.setattr(main,"tg_call",fake_tg)
    with TestClient(main.app) as c:
        uid=989103
        r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid,extra={"user":json.dumps({"id":uid,"username":"BOT_invoice_race"})})})
        assert r.status_code==200
        h={"Authorization":"Bearer "+r.json()["access_token"]}
        response=c.post("/api/billing/create-invoice",headers=h,json={"product_code":"bundle_5_hd"})
        assert response.status_code==409 and "invoice_url" not in response.json()
        assert len(ids)==1
        assert c.get("/api/orders/"+str(ids[0]),headers=h).json()["status"]=="expired"
        async def check():
            async with main.db.acquire() as conn:
                return await conn.fetchval("SELECT invoice_url FROM orders WHERE order_id=$1",ids[0])
        assert c.portal.call(check) is None


def test_production_owner_pilot_invoices(monkeypatch):
    settings=main.settings
    for k,v in {"bot_token":TOKEN,"telegram_webhook_secret":"test-owner-pilot-secret-1234567890123456789",
                "payments_enabled":False,"image_generation_enabled":False,"market_payments_enabled":False,"ai_sales_enabled":False,"rewarded_enabled":False}.items():
        monkeypatch.setattr(settings,k,v)
    calls=[]
    async def fake_tg(method,payload,timeout=5):
        calls.append((method,payload))
        return "https://t.me/$pilot" if method=="createInvoiceLink" else True
    monkeypatch.setattr(main,"tg_call",fake_tg)
    wh={"X-Telegram-Bot-Api-Secret-Token":settings.telegram_webhook_secret}
    owner,other=998711,998712
    with TestClient(main.app) as client:
        for k,v in {"payments_enabled":True,"payment_pilot_user_id":owner,"aura_admin_ids":str(owner),"railway_environment_name":"production","production_bot_sync_enabled":True}.items():
            monkeypatch.setattr(settings,k,v)
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",main.PRODUCTION_ID)
        def login(uid, extra=None):
            r=client.post("/api/auth/session",json={"init_data":signed_init(uid=uid,extra=extra or {})})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]},r.json()["features"]
        other_auth,other_features=login(other)
        auth,features=login(owner,{"start_param":f"ref_{other}"})
        async def linked_referrer():
            async with main.db.acquire() as conn:
                return await conn.fetchval("SELECT referrer_id FROM users WHERE telegram_id=$1",owner)
        assert client.portal.call(linked_referrer)==other
        assert features["payments"] and features["payment_pilot"] and not features["generation"]
        assert not other_features["payments"]
        async def new_asset():
            async with main.db.acquire() as conn:
                return str(await conn.fetchval("INSERT INTO assets(owner_id,preset_code,prompt,preview_png,clean_png) VALUES($1,'test','test',$2,$2) RETURNING asset_id",owner,b"fixture"))
        sample_path="/api/admin/payment-pilot-sample"
        assert client.post(sample_path,json={},headers=other_auth).status_code==403
        sample=client.post(sample_path,json={},headers=auth)
        assert sample.status_code==200,sample.text
        aid=sample.json()["asset"]["asset_id"]
        assert sample.json()["asset"]["is_watermarked"]
        assert client.post(sample_path,json={},headers=auth).json()["asset"]["asset_id"]==aid
        aid2=client.portal.call(new_asset)
        path="/api/billing/create-invoice"
        body={"product_code":"remove_watermark_35","asset_id":aid,"expected_price_xtr":35}
        assert client.post(path,json=body,headers=other_auth).status_code==503
        assert not calls
        assert client.post(path,json={"product_code":"bundle_5_hd","expected_price_xtr":149},headers=auth).status_code==403
        assert client.post(path,json=body|{"expected_price_xtr":34},headers=auth).status_code==403
        inv=client.post(path,json=body,headers=auth)
        assert inv.status_code==200,inv.text
        oid=inv.json()["order_id"]
        assert client.post(path,json=body|{"asset_id":aid2},headers=auth).status_code==409
        q={"id":"pilot1","from":{"id":other},"currency":"XTR","total_amount":35,"invoice_payload":oid}
        client.post("/api/tg/webhook",json={"update_id":9987111,"pre_checkout_query":q},headers=wh)
        assert calls[-1][1]["ok"] is False
        q["from"]["id"]=owner
        client.post("/api/tg/webhook",json={"update_id":9987112,"pre_checkout_query":q|{"total_amount":36}},headers=wh)
        assert calls[-1][1]["ok"] is False
        client.post("/api/tg/webhook",json={"update_id":9987113,"pre_checkout_query":q},headers=wh)
        assert calls[-1][1]["ok"] is True
        payment={"currency":"XTR","total_amount":35,"invoice_payload":oid,"telegram_payment_charge_id":"owner-pilot-synthetic"}
        event={"update_id":9987114,"message":{"from":{"id":owner},"successful_payment":payment}}
        assert client.post("/api/tg/webhook",json=event,headers=wh).status_code==200
        assert client.post("/api/tg/webhook",json=event,headers=wh).status_code==200
        assert client.get("/api/orders/"+oid,headers=auth).json()["status"]=="paid"
        async def referral_entries():
            async with main.db.acquire() as conn:
                return await conn.fetchval("SELECT count(*) FROM referral_ledger WHERE source_order_id=$1",UUID(oid))
        assert client.portal.call(referral_entries)==0
        refund={"update_id":9987115,"message":{"refunded_payment":payment}}
        assert client.post("/api/tg/webhook",json=refund,headers=wh).status_code==200
        assert client.get("/api/orders/"+oid,headers=auth).json()["status"]=="refunded"
        assert client.post(path,json=body|{"asset_id":aid2},headers=auth).status_code==409

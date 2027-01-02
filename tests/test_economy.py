"""Synthetic fixtures only; never issue real Telegram payments."""
import os
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from fastapi import HTTPException

from app import main
from app.economy import market_price, flag_sale, price_for_listing
from app.market import split_sale, record_sale
from app.test_wallet import Purchase, spend
from tests.test_security import signed_init,TOKEN
from tests.test_market import art

@pytest.mark.parametrize("buyers,price",[(0,29),(9,29),(10,39),(49,39),(50,49),(149,49),(150,69),(499,69),(500,99),(50000,99)])
def test_price_tiers_and_integer_splits(buyers,price):
    assert market_price(buyers)==price
    for has_ref in (True,False):
        assert sum(split_sale(price,has_ref).values())==price*100
        assert split_sale(price,has_ref)["author_cents"]==price*60

def test_wallet_price_demo_no_live_mutation():
    w={"balance":5000,"hd":0,"pass_expires":0,"unlocked":[],"listings":[],"receipts":[]}
    for n,price in [(0,29),(10,39),(50,49),(150,69),(500,99)]:
        p=Purchase(product_code="market_sticker_49",request_id=uuid4(),demo_sales=n,expected_price_xtr=price)
        assert spend(w,p,100)
        assert not spend(w,p,100)
        assert w["receipts"][-1]["amount"]==price
    assert w["balance"]==4715 and not w["listings"]
    with pytest.raises(HTTPException) as e:
        spend(w,Purchase(product_code="market_sticker_49",request_id=uuid4(),demo_sales=500,expected_price_xtr=29),100)
    assert e.value.status_code==409 and w["balance"]==4715

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh PostgreSQL and Redis")
def test_market_pricing_and_review(monkeypatch):
    for key,value in {"bot_token":TOKEN,"telegram_webhook_secret":"test-economy-secret-1234567890123456789",
                 "payments_enabled":False,"market_payments_enabled":False,"aura_admin_ids":"933003",
                 "market_moderator_ids":"933003"}.items():
        monkeypatch.setattr(main.settings,key,value)
    calls=[]
    async def fake_tg(method,payload,timeout=5):
        calls.append((method,payload))
        return "https://t.me/$fake-economy" if method=="createInvoiceLink" else True
    monkeypatch.setattr(main,"tg_call",fake_tg)
    uid,shopper,admin,linked=933001,933002,933003,933004
    with TestClient(main.app) as c:
        def auth(i,ref=None):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=i,extra={"start_param":f"ref_{ref}"} if ref else None)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        a=auth(uid);b=auth(shopper);m=auth(admin);l=auth(linked,uid)
        def get(path,h=b):
            r=c.get(path,headers=h);assert r.status_code==200,r.text;return r.json()
        def post(path,h,data):
            return c.post(path,headers=h,json=data)
        draw=c.post("/api/studio/drawing",params={"title":"Economy original"},headers=a|{"Content-Type":"image/png"},content=art("#04a472","triangle"))
        assert draw.status_code==200,draw.text
        sid=post("/api/creator/draft",a,{"asset_id":draw.json()["asset"]["asset_id"],"title":"Economy original","category":"animals","rights_confirmed":True})
        assert sid.status_code==200,sid.text
        from uuid import UUID
        sid=UUID(sid.json()["submission_id"])
        assert post(f"/api/moderation/{sid}/review",m,{"approve":True}).status_code==200
        async def fixture_orders():
            async with main.db.acquire() as conn,conn.transaction():
                await conn.execute("UPDATE creator_submissions SET published_at=now() WHERE submission_id=$1",sid)
                for i in range(11):
                    buyer=933100+i
                    await conn.execute("INSERT INTO users(telegram_id) VALUES($1)",buyer)
                    oid=await conn.fetchval("""INSERT INTO orders(user_id,product_code,listing_id,expected_xtr,status,telegram_payment_charge_id,paid_at)
                        VALUES($1,'market_sticker_49',$2,49,'paid',$3,now()-interval '30 days') RETURNING order_id""",buyer,sid,"econ-fixture-"+str(i))
                    await record_sale(conn,await conn.fetchrow("SELECT * FROM orders WHERE order_id=$1",oid))
                    if i<10:
                        await conn.execute("UPDATE creator_sales SET available_at=now()-interval '1 day' WHERE order_id=$1",oid)
                    if i==0:
                        first=oid
                return first
        first=c.portal.call(fixture_orders)
        item=next(x for x in get("/api/market?q=Economy")["items"] if x["submission_id"]==str(sid))
        assert item["price_sales"]==10 and item["price_xtr"]==39 and item["sales"]==11,item
        for _ in range(2):
            v=post(f"/api/market/{sid}/view",b,{})
            assert v.status_code==200
        assert not v.json()["tracked"]
        assert post(f"/api/market/{sid}/favorite",b,{"enabled":True}).status_code==200
        item=get("/api/market?q=Economy&sort=popular")["items"][0]
        assert item["price_xtr"]==39 and item["trend7"]==4,item
        assert c.get("/api/admin/economy",headers=b).status_code==403
        monkeypatch.setattr(main.settings,"payments_enabled",True)
        monkeypatch.setattr(main.settings,"market_payments_enabled",True)
        monkeypatch.setattr(main.settings,"image_generation_enabled",True)
        monkeypatch.setattr(main.settings,"cloudflare_account_id","0"*32)
        monkeypatch.setattr(main.settings,"cloudflare_api_token","test-only")
        def invoice(h,price):
            return post("/api/billing/create-invoice",h,{"product_code":"market_sticker_49","listing_id":str(sid),"expected_price_xtr":price})
        assert invoice(a,39).status_code==404
        assert invoice(b,29).status_code==409 and not calls
        inv=invoice(b,39);assert inv.status_code==200,inv.text
        assert calls[-1][1]["prices"][0]["amount"]==39
        oid=inv.json()["order_id"]
        # Refund/loss of one verified sale drops the next price, but old quote stays 69.
        async def fixture_refund():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE orders SET status='refunded',refunded_at=now() WHERE order_id=$1",first)
        c.portal.call(fixture_refund)
        assert get("/api/market?q=Economy")["items"][0]["price_xtr"]==29
        wh={"X-Telegram-Bot-Api-Secret-Token":main.settings.telegram_webhook_secret}
        query={"id":"econ-quote","invoice_payload":oid,"from":{"id":shopper},"currency":"XTR","total_amount":39}
        assert post("/api/tg/webhook",wh,{"update_id":9330001,"pre_checkout_query":query}).status_code==200
        assert calls[-1][1]["ok"]
        # A directly referred buyer can buy, but the resulting sale is explicitly flagged.
        inv2=invoice(l,29);assert inv2.status_code==200,inv2.text
        linked_oid=inv2.json()["order_id"]
        q=query|{"id":"econ-ref","invoice_payload":linked_oid,"from":{"id":linked},"total_amount":29}
        assert post("/api/tg/webhook",wh,{"update_id":9330002,"pre_checkout_query":q}).status_code==200
        assert calls[-1][1]["ok"]
        pay={"currency":"XTR","total_amount":29,"invoice_payload":linked_oid,"telegram_payment_charge_id":"econ-ref-paid"}
        reconciliation="/api/admin/payment-reconciliation?kind=ledger"
        assert c.get(reconciliation,headers=b).status_code==403
        before=get(reconciliation,m)
        assert before["read_only"] and before["manual_reconciliation_required"] and before["payouts_enabled"] is False
        assert before["withdrawable_cents"]==0 and before["unit"]=="hundredths_of_XTR"
        assert post("/api/tg/webhook",wh,{"update_id":9330003,"message":{"from":{"id":linked},"successful_payment":pay}}).status_code==200
        assert post("/api/tg/webhook",wh,{"update_id":9330013,"message":{"from":{"id":linked},"successful_payment":pay}}).status_code==200
        after=get(reconciliation,m)["summary"]
        for key,delta in (("paid_orders",1),("paid_gross_cents",2900),("paid_author_cents",1740),
                          ("paid_platform_cents",870),("paid_referral_cents",0),("paid_reserve_cents",290)):
            assert after[key]==before["summary"][key]+delta,key
        assert after["inconsistent_splits"]==before["summary"]["inconsistent_splits"]
        review=next(x for x in get("/api/admin/economy",m)["items"] if x["order_id"]==linked_oid)
        assert review["flags"]==["referral_link"] and review["can_review"]
        status=get("/api/creator/status",a)
        assert status["review_cents"]==1740
        assert next(x for x in status["ledger"] if x["order_id"]==linked_oid)["status"]=="risk_review"
        assert post(f"/api/admin/economy/{linked_oid}/decision",b,{"decision":"cleared","reason":"checked"}).status_code==403
        assert post(f"/api/admin/economy/{linked_oid}/decision",m,{"decision":"cleared","reason":"Manual fixture review"}).status_code==200
        assert post(f"/api/admin/economy/{linked_oid}/decision",m,{"decision":"blocked","reason":"retry"}).status_code==409
        assert get("/api/creator/status",a)["payouts_enabled"] is False
        assert post("/api/tg/webhook",wh,{"update_id":9330004,"message":{"refunded_payment":pay}}).status_code==200
        assert post("/api/tg/webhook",wh,{"update_id":9330014,"message":{"refunded_payment":pay}}).status_code==200
        refunded=get(reconciliation,m)["summary"]
        for key in ("paid_orders","paid_gross_cents","paid_author_cents","paid_platform_cents","paid_referral_cents","paid_reserve_cents"):
            assert refunded[key]==before["summary"][key],key
        assert refunded["refunded_orders"]==before["summary"]["refunded_orders"]+1
        assert refunded["refunded_gross_cents"]==before["summary"]["refunded_gross_cents"]+2900
        assert refunded["refunded_reserve_cents"]==before["summary"]["refunded_reserve_cents"]+290
        assert get("/api/creator/status",a)["review_cents"]==0
        assert get("/api/market?q=Economy")["items"][0]["price_xtr"]==29
        # Three distinct BOT buyers referred by the author within a day:
        # add cohort evidence to pending sales, preserve prior review decisions.
        async def cohort():
            async with main.db.acquire() as conn,conn.transaction():
                ids=[]
                for n in range(3):
                    buyer=933200+n
                    await conn.execute("INSERT INTO users(telegram_id,username,referrer_id) VALUES($1,$2,$3)",
                                       buyer,f"BOT_cohort_{n}",uid)
                    oid=await conn.fetchval("""INSERT INTO orders(user_id,product_code,listing_id,expected_xtr,status,telegram_payment_charge_id,paid_at)
                        VALUES($1,'market_sticker_49',$2,29,'paid',$3,now()) RETURNING order_id""",buyer,sid,f"BOT-cohort-pay-{n}")
                    await record_sale(conn,await conn.fetchrow("SELECT * FROM orders WHERE order_id=$1",oid))
                    ids.append(oid)
                    if n==0:
                        await conn.execute("""UPDATE market_sale_reviews SET status='cleared',reviewed_by=$2,
                            reviewed_at=now(),decision_reason='BOT reviewed before cohort' WHERE order_id=$1""",oid,admin)
                first=await conn.fetchrow("SELECT status,flags FROM market_sale_reviews WHERE order_id=$1",ids[0])
                assert first["status"]=="cleared" and first["flags"]==["referral_link"]
                for oid in ids[1:]:
                    row=await conn.fetchrow("SELECT status,flags FROM market_sale_reviews WHERE order_id=$1",oid)
                    assert row["status"]=="pending" and set(row["flags"])=={"referral_link","shared_referrer_purchases"}
                    await flag_sale(conn,oid,await conn.fetchval("SELECT user_id FROM orders WHERE order_id=$1",oid),uid)
                    assert len(await conn.fetchval("SELECT flags FROM market_sale_reviews WHERE order_id=$1",oid))==2
                assert await conn.fetchval("SELECT count(*) FROM market_clean_sales WHERE order_id=ANY($1::uuid[])",ids)==0
                # A separate common referrer (no direct buyer-author link):
                # only the third distinct purchaser triggers the whole cohort.
                ref=933210
                await conn.execute("INSERT INTO users(telegram_id,username) VALUES($1,'BOT_independent_referrer')",ref)
                unrelated=[]
                for n in range(3):
                    buyer=933211+n
                    await conn.execute("INSERT INTO users(telegram_id,username,referrer_id) VALUES($1,$2,$3)",
                                       buyer,f"BOT_independent_{n}",ref)
                    oid=await conn.fetchval("""INSERT INTO orders(user_id,product_code,listing_id,expected_xtr,status,telegram_payment_charge_id,paid_at)
                        VALUES($1,'market_sticker_49',$2,29,'paid',$3,now()) RETURNING order_id""",buyer,sid,f"BOT-independent-pay-{n}")
                    await record_sale(conn,await conn.fetchrow("SELECT * FROM orders WHERE order_id=$1",oid))
                    unrelated.append(oid)
                    if n<2:
                        assert await conn.fetchval("SELECT flags FROM market_sale_reviews WHERE order_id=$1",oid) is None
                for oid in unrelated:
                    assert await conn.fetchval("SELECT flags FROM market_sale_reviews WHERE order_id=$1",oid)==["shared_referrer_purchases"]
                assert await conn.fetchval("SELECT count(*) FROM market_clean_sales WHERE order_id=ANY($1::uuid[])",unrelated)==0
        c.portal.call(cohort)
        # Keep the shared integration database's public catalog isolated from later tests.
        assert post(f"/api/moderation/{sid}/review",m,{"approve":False,"reason":"End of isolated pricing fixture"}).status_code==200

        # The accepted checkout predates rejection. A signed synthetic receipt
        # must never be booked as a delivered sale, even on replay.
        late={"currency":"XTR","total_amount":39,"invoice_payload":oid,"telegram_payment_charge_id":"BOT-undeliverable-market"}
        snapshot=get(reconciliation,m)["summary"]
        for event_id in (9330020,9330021):
            assert post("/api/tg/webhook",wh,{"update_id":event_id,"message":{"from":{"id":shopper},"successful_payment":late}}).status_code==200
        async def late_status():
            async with main.db.acquire() as conn:
                order=await conn.fetchval("SELECT status FROM orders WHERE order_id=$1",UUID(oid))
                assert order=="checkout"
                assert await conn.fetchval("SELECT count(*) FROM creator_sales WHERE order_id=$1",UUID(oid))==0
                assert await conn.fetchval("SELECT reason FROM payment_exceptions WHERE charge_id=$1",late["telegram_payment_charge_id"])=="unavailable_market_delivery"
        c.portal.call(late_status)
        fresh=get(reconciliation,m)["summary"]
        assert fresh["paid_orders"]==snapshot["paid_orders"]
        assert fresh["paid_reserve_cents"]==snapshot["paid_reserve_cents"]
        assert fresh["unresolved_xtr"]==snapshot["unresolved_xtr"]+39
        # Only a simulated incoming refund receipt resolves the exception; no refund API call.
        assert post("/api/tg/webhook",wh,{"update_id":9330022,"message":{"refunded_payment":late}}).status_code==200
        assert get(reconciliation,m)["summary"]["unresolved_xtr"]==snapshot["unresolved_xtr"]
        assert all(method in ("createInvoiceLink","answerPreCheckoutQuery") for method,_ in calls)

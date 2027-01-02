import os
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main
from app.test_wallet import Purchase, STAGING_ID, enabled, spend, initial_state
from tests.test_security import signed_init, TOKEN

@pytest.fixture
def sandbox(monkeypatch):
    uid=8912345671
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    for k,v in (("test_wallet_user_id",uid),("test_wallet_initial_balance",5000),("payments_enabled",False),
                ("market_payments_enabled",False),("bot_token",TOKEN)):
        monkeypatch.setattr(main.settings,k,v)
    return uid

def test_wallet_isolation_and_arithmetic(sandbox,monkeypatch):
    assert enabled(sandbox) and not enabled(sandbox+1)
    w=initial_state()
    body=Purchase(product_code="bundle_5_hd",request_id=uuid4())
    assert spend(w,body,100)
    assert not spend(w,body,100)
    assert w["balance"]==4851 and w["hd"]==5
    aid=uuid4()
    spend(w,Purchase(product_code="use_hd",request_id=uuid4(),asset_id=aid),100)
    assert w["hd"]==4 and str(aid) in w["unlocked"]
    with pytest.raises(HTTPException):
        spend(w,Purchase(product_code="remove_watermark_35",request_id=uuid4(),asset_id=aid),100)
    spend(w,Purchase(product_code="creator_pass_7d",request_id=uuid4()),100)
    assert w["pass_expires"]==100+7*86400
    spend(w,Purchase(product_code="market_sticker_49",request_id=uuid4()),100,True)
    assert sum(w["receipts"][-1]["split"].values())==2900
    assert w["receipts"][-1]["split"]["author_cents"]==1740 and w["balance"]==4773
    w["balance"]=0
    with pytest.raises(HTTPException) as e:
        spend(w,Purchase(product_code="bundle_5_hd",request_id=uuid4()),100)
    assert e.value.status_code==402
    monkeypatch.setattr(main.settings,"payments_enabled",True)
    assert not enabled(sandbox)
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","production")
    assert not enabled(sandbox)

def test_listing_purchase_receipt_and_no_second_debit(sandbox):
    w=initial_state()
    sid=uuid4()
    body=Purchase(product_code="market_sticker_49",request_id=uuid4(),listing_id=sid,expected_price_xtr=29)
    assert spend(w,body,100,quoted_price=29,listing_title="BOT Оригинальный стикер")
    assert w["receipts"][-1]["listing_title"]=="BOT Оригинальный стикер"
    assert w["listings"]==[str(sid)] and w["balance"]==4971
    assert not spend(w,body,110,quoted_price=29,listing_title="Изменённое имя")
    assert w["receipts"][-1]["listing_title"]=="BOT Оригинальный стикер"
    with pytest.raises(HTTPException) as e:
        spend(w,Purchase(product_code="market_sticker_49",request_id=uuid4(),listing_id=sid,expected_price_xtr=29),111,quoted_price=29)
    assert e.value.status_code==409 and w["balance"]==4971 and len(w["receipts"])==1

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires integration services")
def test_staging_wallet_http(sandbox):
    with TestClient(main.app) as c:
        def auth(uid):
            d=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert d.status_code==200,d.text
            return {"Authorization":"Bearer "+d.json()["access_token"]}
        a=auth(sandbox)
        b=auth(sandbox+1)
        assert c.get("/api/test-wallet",headers=b).status_code==404
        assert c.get("/api/test-wallet").status_code==401
        p=c.get("/api/me",headers=a).json()
        assert p["features"]["test_wallet"] and p["features"]["test_wallet_balance"]==5000
        d={"product_code":"bundle_5_hd","request_id":str(uuid4())}
        x=c.post("/api/test-wallet/purchase",json=d,headers=a)
        assert x.status_code==200,x.text
        assert x.json()["balance"]==4851
        assert c.post("/api/test-wallet/purchase",json=d,headers=a).json()["balance"]==4851
        y=c.post("/api/test-wallet/purchase",json={"product_code":"remove_watermark_35","asset_id":str(uuid4()),"request_id":str(uuid4())},headers=a)
        assert y.status_code==404
        assert c.post("/api/billing/create-invoice",json={"product_code":"bundle_5_hd"},headers=a).status_code>=400
        assert c.get("/api/me",headers=a).json()["user"]["clean_credits"]==p["user"]["clean_credits"]
        assert c.get("/api/test-wallet",headers=a).json()["hd"]==5
        # Moderation approval does not expose a listing until its owner publishes.
        from tests.test_market import art
        png=art("#11ddee","triangle")
        async def listing_fixture():
            async with main.db.acquire() as conn:
                aid=await conn.fetchval("""INSERT INTO assets(owner_id,preset_code,prompt,preview_png,clean_png)
                    VALUES($1,'drawing','BOT wallet private fixture',$2,$2) RETURNING asset_id""",sandbox+1,png)
                return await conn.fetchval("""INSERT INTO creator_submissions(owner_id,asset_id,title,category,pixel_hash,perceptual_hash,status)
                    VALUES($1,$2,'BOT wallet private fixture','other',$3,'0000000000000000','approved') RETURNING submission_id""",
                    sandbox+1,aid,str(uuid4()))
        sid=c.portal.call(listing_fixture)
        purchase={"product_code":"market_sticker_49","listing_id":str(sid),"request_id":str(uuid4()),"expected_price_xtr":29}
        assert c.post("/api/test-wallet/purchase",headers=a,json=purchase).status_code==404
        assert c.get("/api/test-wallet",headers=a).json()["balance"]==4851
        assert c.post(f"/api/creator/{sid}/publish",headers=b).status_code==200
        paid=c.post("/api/test-wallet/purchase",headers=a,json=purchase)
        assert paid.status_code==200 and paid.json()["balance"]==4822,paid.text
        # Both buyer debit and seller test record are written atomically, once.
        assert c.post("/api/test-wallet/purchase",headers=a,json=purchase).json()["balance"]==4822
        s=c.get("/api/creator/status",headers=b).json()
        sales=s["test_sales"]
        assert sales["simulated"] and sales["currency"]=="T★" and sales["sales"]==1
        assert sales["gross_xtr"]==29 and sales["author_cents"]==1740
        assert sales["platform_cents"]==870 and sales["reserve_cents"]==290 and sales["referral_cents"]==0
        assert sales["items"][0]["listing_id"]==str(sid)
        assert "buyer_id" not in sales["items"][0] and "telegram_id" not in sales["items"][0]
        assert s["earned_cents"]==0 and not s["payouts_enabled"]
        assert c.get("/api/creator/status",headers=a).json()["test_sales"]["sales"]==0
        assert c.get(f"/api/market/{sid}/purchased",headers=a).status_code>=400
        async def hide_fixture():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE creator_submissions SET status='rejected',published_at=NULL WHERE submission_id=$1",sid)
        c.portal.call(hide_fixture)

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires integration services")
def test_independent_beta_testers(sandbox,monkeypatch):
    from app.test_wallet import BETA_ACTIVE, BETA_ALL
    from concurrent.futures import ThreadPoolExecutor
    admin_id=sandbox+10
    monkeypatch.setattr(main.settings,"aura_admin_ids",str(admin_id))
    monkeypatch.setattr(main.settings,"ai_sales_enabled",False)
    with TestClient(main.app) as c:
        def auth(uid):
            d=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert d.status_code==200,d.text
            return {"Authorization":"Bearer "+d.json()["access_token"]}
        admin=auth(admin_id)
        a=auth(sandbox+11); b=auth(sandbox+12)
        target=sandbox+11
        path=f"/api/admin/testers/{target}"
        def change(h,action="grant"):
            return c.post(path,headers=h,json={"action":action})
        assert c.get(path,headers=a).status_code==403
        assert change(a).status_code==403
        assert c.get("/api/test-wallet",headers=a).status_code==404
        assert c.get("/api/me",headers=admin).json()["features"]["beta_management"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            grants=list(pool.map(lambda _:change(admin),range(2)))
        assert all(x.status_code==200 for x in grants)
        assert grants[0].json()["expires_at"]==grants[1].json()["expires_at"]
        assert c.get("/api/me",headers=a).json()["features"]["test_wallet"]
        assert c.get("/api/test-wallet",headers=b).status_code==404
        # A deployed database may retain old catalog rows. The server is the canonical pricing source.
        async def prices(pass_price,sticker_price):
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE products SET price_xtr=$1 WHERE product_code='creator_pass_7d'",pass_price)
                await conn.execute("UPDATE products SET price_xtr=$1 WHERE product_code='market_sticker_49'",sticker_price)
        c.portal.call(prices,99,49)
        try:
            for code,price in (("creator_pass_7d",49),("market_sticker_49",29)):
                x=c.post("/api/test-wallet/purchase",headers=a,json={"product_code":code,"request_id":str(uuid4()),"expected_price_xtr":price})
                assert x.status_code==200,x.text
            assert x.json()["balance"]==2922
        finally:
            c.portal.call(prices,49,29)
        assert c.post("/api/billing/create-invoice",headers=a,json={"product_code":"bundle_5_hd"}).status_code==503
        assert not c.get("/api/me",headers=a).json()["user"]["is_admin"]
        assert change(admin,"revoke").status_code==200
        assert c.get("/api/test-wallet",headers=a).status_code==404
        assert change(admin).status_code==200
        assert c.get("/api/test-wallet",headers=a).json()["balance"]==2922
        # Expiry, staging gate and global cap are independent of the permanent wallet.
        async def expire():
            await main.cache.zadd(BETA_ACTIVE,{str(target):1})
        c.portal.call(expire)
        assert c.get("/api/test-wallet",headers=a).status_code==404
        assert change(admin).status_code==200
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","production")
        assert c.get("/api/test-wallet",headers=a).status_code==404
        assert change(admin).status_code==404
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
        monkeypatch.setattr(main.settings,"ai_sales_enabled",True)
        assert c.get("/api/test-wallet",headers=a).status_code==404
        monkeypatch.setattr(main.settings,"ai_sales_enabled",False)
        async def fill():
            now,_=await main.cache.time()
            await main.cache.zadd(BETA_ACTIVE,{str(99000+i):now+60 for i in range(10)})
        c.portal.call(fill)
        assert c.post(f"/api/admin/testers/{sandbox+12}",headers=admin,json={"action":"grant"}).status_code==429
        async def cleanup():
            await main.cache.delete(BETA_ACTIVE,BETA_ALL)
        c.portal.call(cleanup)

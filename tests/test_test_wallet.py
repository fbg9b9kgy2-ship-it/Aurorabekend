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

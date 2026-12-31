import os
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient
import pytest
from app import main,creative_orders
from app.test_wallet import STAGING_ID
from tests.test_security import signed_init,TOKEN

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_creative_requests_closed_beta(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"aura_admin_ids","991201")
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    monkeypatch.setattr(main.settings,"market_payments_enabled",False)
    monkeypatch.setattr(main.settings,"ai_sales_enabled",False)
    with TestClient(main.app) as c:
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        adm,owner,artist,outsider=map(auth,[991201,991202,991203,991204])
        for uid in (991202,991203):
            assert c.post(f"/api/admin/testers/{uid}",headers=adm,json={"action":"grant"}).status_code==200
        assert c.get("/api/me",headers=owner).json()["features"]["creative_orders"]
        path="/api/creative-requests"
        assert c.get(path,headers=outsider).status_code==404
        data={"title":"BOT creative test", "brief":"Create an original character sticker","kind":"sticker","rights_confirmed":True}
        for invalid in ({"title":"BOT\x00test"},{"brief":"A long brief\u202e with direction override"},{"rights_confirmed":1},{"rights_confirmed":False}):
            assert c.post(path,headers=owner,json=data|invalid).status_code==422
        r=c.post(path,headers=owner,json=data);assert r.status_code==200,r.text
        rid=r.json()["request_id"]; assert r.json()["status"]=="pending"
        assert c.get(path,headers=artist).json()["items"]==[]
        assert c.get(path+"?scope=mine",headers=owner).json()["items"][0]["status"]=="pending"
        q="/api/admin/creative-requests"
        assert c.get(q,headers=artist).status_code==403
        assert c.post(q+"/"+rid+"/review",headers=adm,json={"approve":"true"}).status_code==422
        assert c.post(q+"/"+rid+"/review",headers=adm,json={"approve":False,"reason":"bad\x00reason"}).status_code==422
        def access(uid,action):
            assert c.post(f"/api/admin/testers/{uid}",headers=adm,json={"action":action}).status_code==200
        access(991202,"revoke")
        assert c.post(q+"/"+rid+"/review",headers=adm,json={"approve":True}).status_code==409
        access(991202,"grant")
        assert c.post(q+"/"+rid+"/review",headers=adm,json={"approve":True}).status_code==200
        listing=c.get(path,headers=artist).json()["items"][0]
        assert listing["request_id"]==rid and "owner_id" not in listing
        assert c.post(path+"/"+rid+"/offer",headers=owner,json={}).status_code==404
        access(991202,"revoke")
        assert c.get(path,headers=artist).json()["items"]==[]
        assert c.post(path+"/"+rid+"/offer",headers=artist,json={}).status_code==404
        access(991202,"grant")
        def try_offer(_):return c.post(path+"/"+rid+"/offer",headers=artist,json={})
        with ThreadPoolExecutor(max_workers=2) as pool: offers=list(pool.map(try_offer,range(2)))
        assert all(r.status_code==200 for r in offers)
        oid=offers[0].json()["offer_id"]
        assert offers[1].json()["offer_id"]==oid
        assert c.get(path+"/"+rid+"/offers",headers=artist).status_code==404
        assert len(c.get(path+"/"+rid+"/offers",headers=owner).json()["items"])==1
        assert c.post(path+"/"+rid+"/select",headers=artist,json={"offer_id":oid}).status_code==404
        access(991203,"revoke")
        assert c.get(path+"?scope=mine",headers=owner).json()["items"][0]["offers"]==0
        assert c.get(path+"/"+rid+"/offers",headers=owner).json()["items"]==[]
        assert c.post(path+"/"+rid+"/select",headers=owner,json={"offer_id":oid}).status_code==404
        access(991203,"grant")
        assert c.get(path+"/"+rid+"/offers",headers=owner).json()["items"][0]["offer_id"]==oid
        assert c.post(path+"/"+rid+"/select",headers=owner,json={"offer_id":oid}).json()["status"]=="assigned"
        assert c.get(path+"?scope=mine",headers=artist).json()["items"][0]["selected"]
        assert c.post(path+"/"+rid+"/close",headers=artist,json={}).status_code==404
        assert c.post(path+"/"+rid+"/close",headers=owner,json={}).json()["status"]=="closed"
        assert c.get(path,headers=artist).json()["items"]==[]
        # No access if real payments are enabled, even with existing tester enrollment.
        monkeypatch.setattr(main.settings,"payments_enabled",True)
        assert c.get(path,headers=owner).status_code==404
        monkeypatch.setattr(main.settings,"payments_enabled",False)
        for uid in (991202,991203):
            assert c.post(f"/api/admin/testers/{uid}",headers=adm,json={"action":"revoke"}).status_code==200

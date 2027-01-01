import os
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from app import main
from app import beta_access
from app.beta_access import POLICY_VERSION, CHECKLIST_VERSION, CHECKLIST, CHECKLIST_IDS
from app.test_wallet import STAGING_ID,BETA_ACTIVE,BETA_ALL
from tests.test_security import signed_init,TOKEN

def test_checklist_catalog():
    assert main.normalize_language("uk-UA")=="uk"
    assert main.normalize_language("EN_us")=="en"
    assert main.normalize_language("pl")=="ru"
    assert main.normalize_language({"language":"en"})=="ru"
    assert beta_access.VOLUNTEER_TARGET==10
    assert len(CHECKLIST)==len(CHECKLIST_IDS)==23
    assert len({x[1] for x in CHECKLIST})==7

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires local Postgres/Redis")
def test_closed_beta_permissions_policy_and_refund(monkeypatch,caplog):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    for k,v in {"bot_token":TOKEN,"aura_admin_ids":"997801","closed_beta_enabled":True,
                "payments_enabled":False,"market_payments_enabled":False,"ai_sales_enabled":False,
                "test_wallet_user_id":0,"beta_ai_tester_id":0}.items():
        monkeypatch.setattr(main.settings,k,v)
    with TestClient(main.app) as c:
        def auth(uid,language="ru",query_id="first"):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid,extra={"query_id":query_id,"user":json.dumps({"id":uid,"username":"BOT_beta_"+str(uid),"language_code":language})})})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        admin,a,b=auth(997801),auth(997802,"uk-UA"),auth(997803,"en-US")
        assert c.get("/api/beta/status",headers=a).json()["language"]=="uk"
        assert c.get("/api/beta/status",headers=b).json()["language"]=="en"
        assert c.post("/api/preferences/language",json={"language":"en"}).status_code==401
        assert c.post("/api/preferences/language",headers=a,json={"language":"de"}).status_code==422
        assert c.post("/api/preferences/language",headers=a,json={"language":"en"}).json()=={"language":"en"}
        assert c.get("/api/beta/status",headers=a).json()["language"]=="en"
        assert c.get("/api/beta/status",headers=admin).json()["language"]=="ru"
        a=auth(997802,"ru","second")
        assert c.get("/api/beta/status",headers=a).json()["language"]=="en"
        assert c.get("/api/me",headers=a).status_code==403
        path="/api/admin/testers/997802"
        assert c.get("/api/beta/policy").json()["version"]==POLICY_VERSION
        assert c.get("/api/beta/status").status_code==401
        assert c.get("/api/beta/status",headers=a).json()["eligible"] is False
        for p in ("/api/beta/checklist","/api/me","/api/assets","/api/market","/api/test-wallet","/api/admin/users"):
            assert c.get(p,headers=a).status_code==403,p
        assert c.post("/api/studio/generate",headers=a,json={"prompt":"BOT test"}).status_code==403
        data={"version":POLICY_VERSION,"terms":True,"privacy_acknowledged":True,"adult":True}
        assert c.post("/api/beta/accept",headers=a,json=data).status_code==403
        volunteer={"version":POLICY_VERSION,"platform":"ios","adult":True,"privacy_acknowledged":True}
        assert c.post("/api/beta/apply",json=volunteer).status_code==401
        assert c.post("/api/beta/apply",headers=a,json=volunteer|{"adult":False}).status_code==422
        assert not c.get("/api/beta/status",headers=a).json()["recruitment_full"]
        monkeypatch.setattr(beta_access,"VOLUNTEER_TARGET",1)
        assert c.post("/api/beta/apply",headers=a,json=volunteer).json()=={"applied":True,"created":True}
        assert c.get("/api/beta/status",headers=b).json()["recruitment_full"] is True
        assert c.post("/api/beta/apply",headers=b,json=volunteer).status_code==429
        assert "AURA_BETA_RECRUITMENT_FULL total=1" in caplog.text
        assert c.post("/api/beta/apply",headers=a,json=volunteer).json()=={"applied":True,"created":False}
        assert c.get("/api/beta/status",headers=a).json()["applied"] is True
        assert c.get("/api/beta/status",headers=a).json()["eligible"] is False
        assert c.get("/api/admin/beta/applications",headers=a).status_code==403
        snapshot=c.get("/api/admin/beta/applications",headers=admin).json()
        assert snapshot["limit"]==1 and snapshot["recruitment_full"]
        queue=snapshot["items"]
        assert len([x for x in queue if x["telegram_id"]==997802])==1
        assert next(x for x in queue if x["telegram_id"]==997802)["platform"]=="ios"
        assert c.post(path,headers=b,json={"action":"grant"}).status_code==403
        assert c.post(path,headers=admin,json={"action":"grant"}).status_code==200
        assert c.get("/api/beta/status",headers=a).json()["invited"] is True
        assert c.post("/api/beta/apply",headers=a,json=volunteer).status_code==409
        assert c.get("/api/me",headers=a).status_code==403
        assert c.get("/api/beta/checklist",headers=a).status_code==403
        for bad in ({"version":"old"},{"adult":False},{"terms":False},{"privacy_acknowledged":False},{"adult":"true"}):
            assert c.post("/api/beta/accept",headers=a,json=data|bad).status_code==422
        assert c.post("/api/beta/accept",headers=a,json=data).json()["eligible"] is True
        assert c.post("/api/beta/accept",headers=a,json=data).json()["eligible"] is True
        assert c.get("/api/me",headers=a).status_code==200
        checklist="/api/beta/checklist"
        owner_check="/api/admin/beta/checklist/997802"
        first=c.get(checklist,headers=a).json()
        assert first["total"]==23 and first["checked"]==0 and first["self_reported"]
        def mark(task,result,h=a,version=CHECKLIST_VERSION):
            return c.post(checklist,headers=h,json={"version":version,"task_id":task,"result":result})
        assert mark("access","passed",b).status_code==403
        assert mark("unknown","passed").status_code==422
        assert mark("access","passed",version="old").status_code==422
        assert mark("access","passed").json()["checked"]==1
        assert mark("access","passed").json()["counts"]["passed"]==1
        assert mark("tabs","issue").json()["counts"]["issue"]==1
        assert mark("layout","blocked").json()["checked"]==2
        assert c.get(checklist,headers=a).json()["counts"]=={"todo":20,"passed":1,"issue":1,"blocked":1}
        assert c.get(owner_check,headers=admin).json()==c.get(checklist,headers=a).json()
        assert c.get(owner_check,headers=a).status_code==403
        assert c.get("/api/admin/beta/checklist/997803",headers=admin).json()["checked"]==0
        assert mark("layout","todo").json()["counts"]["blocked"]==0
        assert c.get("/api/admin/users",headers=a).status_code==403
        assert c.post("/api/billing/create-invoice",headers=a,json={"product_code":"bundle_5_hd"}).status_code==503
        receipt=str(uuid4())
        p=c.post("/api/test-wallet/purchase",headers=a,json={"product_code":"bundle_5_hd","request_id":receipt})
        assert p.status_code==200,p.text
        assert p.json()["balance"]==2851
        rr={"kind":"test","reference_id":receipt,"reason":"BOT test refund request"}
        assert c.post("/api/beta/refund-request",headers=b,json=rr).status_code==404
        r=c.post("/api/beta/refund-request",headers=a,json=rr)
        assert r.status_code==200,r.text
        assert r.json()["money_moved"] is False
        assert c.post("/api/beta/refund-request",headers=a,json=rr).json()["ticket_id"]==r.json()["ticket_id"]
        assert c.get("/api/test-wallet",headers=a).json()["balance"]==2851
        assert any(x["ticket_id"]==r.json()["ticket_id"] for x in c.get("/api/support/history",headers=a).json()["items"])
        assert c.post(path,headers=admin,json={"action":"revoke"}).status_code==200
        assert c.get("/api/me",headers=a).status_code==403
        assert c.get(checklist,headers=a).status_code==403
        assert c.get("/api/support/history",headers=a).status_code==200
        assert c.post(path,headers=admin,json={"action":"grant"}).status_code==200
        assert c.get(checklist,headers=a).json()["checked"]==2
        async def expire_and_count():
            async with main.db.acquire() as conn:
                count=await conn.fetchval("SELECT count(*) FROM beta_policy_acceptances WHERE user_id=997802")
            await main.cache.zadd(BETA_ACTIVE,{"997802":1})
            return count
        assert c.portal.call(expire_and_count)==1
        assert c.get("/api/me",headers=a).status_code==403
        assert c.get(checklist,headers=a).status_code==403
        # Staging-only gate; existing production behavior is not changed.
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","not-staging")
        assert c.get("/api/me",headers=b).status_code==200
        assert c.get(checklist,headers=a).status_code==404
        assert c.post("/api/beta/apply",headers=b,json=volunteer).status_code==404
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
        async def clean():
            await main.cache.zrem(BETA_ACTIVE,"997802")
            await main.cache.srem(BETA_ALL,"997802")
        c.portal.call(clean)

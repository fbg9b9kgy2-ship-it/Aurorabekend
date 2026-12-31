import json
import os
import pytest
from fastapi.testclient import TestClient
from app import main,antifraud
from app.test_wallet import STAGING_ID
from tests.test_security import signed_init,TOKEN
from tests.test_market import art

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_antifraud_closed_beta(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    for k,v in {"bot_token":TOKEN,"aura_admin_ids":"992301","payments_enabled":False,
                "market_payments_enabled":False,"ai_sales_enabled":False}.items():
        monkeypatch.setattr(main.settings,k,v)
    monkeypatch.setattr(antifraud,"NEW_ACCOUNT_DAILY_LIMIT",2)
    with TestClient(main.app) as c:
        def auth(uid,ref=None):
            extra={"user":json.dumps({"id":uid,"username":f"BOT_{uid}"})}
            if ref: extra["start_param"]=f"ref_{ref}"
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid,extra=extra)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        def post(path,h,d=None):
            return c.post(path,headers=h,json=d or {})
        admin,author=auth(992301),auth(992302)
        actors=[auth(uid,992302) for uid in range(992303,992308)]
        assert c.get("/api/me",headers=admin).json()["features"]["antifraud"]
        path="/api/admin/antifraud"
        assert c.get(path,headers=actors[0]).status_code==403
        assert post(path+"/scan",actors[0]).status_code==403
        assert c.get(path).status_code==401
        a=c.post("/api/studio/drawing",params={"title":"BOT antifraud artwork"},headers=author|{"Content-Type":"image/png"},content=art("#b89f00","circle"))
        assert a.status_code==200,a.text
        r=post("/api/creator/draft",author,{"asset_id":a.json()["asset"]["asset_id"],"title":"BOT antifraud artwork","category":"other","rights_confirmed":True})
        assert r.status_code==200,r.text
        sid=r.json()["submission_id"]
        assert post(f"/api/moderation/{sid}/review",admin,{"approve":True}).status_code==200
        key=next(x["creator_key"] for x in c.get("/api/market?q=BOT%20antifraud",headers=actors[0]).json()["items"] if x["submission_id"]==sid)
        r=post("/api/contests/enter",author,{"submission_id":sid});assert r.status_code==200,r.text
        eid=r.json()["entry_id"]
        lp=f"/api/market/{sid}/like"; fp=f"/api/creators/{key}/follow"
        for h in actors:
            assert post(lp,h,{"enabled":True}).status_code==200
            assert post(lp,h,{"enabled":True}).status_code==200
            assert post(fp,h,{"enabled":True}).status_code==200
            assert post("/api/contests/vote",h,{"entry_id":eid}).status_code==200
            assert post("/api/contests/vote",h,{"entry_id":eid}).status_code==409
        scan=post(path+"/scan",admin);assert scan.status_code==200,scan.text
        assert scan.json()["created"]>=6 and scan.json()["automatic_sanctions"] is False
        assert post(path+"/scan",admin).json()["created"]==0
        q=c.get(path,headers=admin).json()
        expected={"like_referral_cluster","vote_referral_cluster","like_new_accounts","vote_new_accounts","referral_burst","follow_new_accounts"}
        cases=[x for x in q["items"] if x["target_key"] in (sid,eid,key)]
        assert {x["kind"] for x in cases}==expected
        assert all(x["evidence_count"]==5 and "reviewed_by" not in x for x in cases)
        target=path+"/"+cases[0]["case_id"]+"/review"
        decision={"decision":"dismissed","reason":"BOT legitimate test cohort"}
        assert post(target,actors[0],decision).status_code==403
        assert post(target,admin,decision).status_code==200
        assert post(target,admin,decision).status_code==200
        assert post(target,admin,{"decision":"reviewed","reason":"changed decision"}).status_code==409
        assert post(path+"/scan",admin).json()["created"]==0
        assert c.get(path+"?status=dismissed",headers=admin).json()["items"][0]["status"]=="dismissed"
        # Removing remains available after reaching budget; re-adding is a new action.
        assert post(lp,actors[0],{"enabled":False}).status_code==200
        assert post(lp,actors[0],{"enabled":True}).status_code==429
        assert c.get("/api/me",headers=actors[0]).json()["user"]["is_frozen"] is False
        # The staging switch and payment flags fail closed.
        monkeypatch.setattr(main.settings,"payments_enabled",True)
        assert c.get(path,headers=admin).status_code==404
        monkeypatch.setattr(main.settings,"payments_enabled",False)
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","not-staging")
        assert post(path+"/scan",admin).status_code==404
        # This suite shares a fresh local test DB across tests. Retire our
        # BOT contest fixture so existing leaderboard tests remain independent.
        async def retire():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE creator_submissions SET status='rejected' WHERE submission_id=$1",__import__("uuid").UUID(sid))
        c.portal.call(retire)

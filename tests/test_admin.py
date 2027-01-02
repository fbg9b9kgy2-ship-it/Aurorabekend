import os
import re
from pathlib import Path
from uuid import UUID
import pytest
from fastapi.testclient import TestClient
from app import main
from app.admin import allowed_action
from app.images import PRESETS
from app.market import CATEGORIES
from tests.test_market import art
from tests.test_security import signed_init,TOKEN

def test_ban_policy_and_genres():
    assert allowed_action("partial","POST","/api/studio/drawing")
    assert not allowed_action("full","POST","/api/studio/drawing")
    assert not allowed_action("partial","POST","/api/billing/create-invoice")
    assert allowed_action("full","POST","/api/reports")
    assert allowed_action("full","POST","/api/privacy/request")
    assert allowed_action("full","GET","/api/creator/status")
    assert not allowed_action("full","GET","/api/assets")
    assert not allowed_action("partial","GET","/api/admin/users")
    html=Path(__file__).resolve().parents[1].joinpath("frontend/index.html").read_text()
    presets=html.split("const presets = [",1)[1].split("];",1)[0]
    ids=re.findall(r'\[\s*["\']([a-z_]+)["\']\s*,',presets)
    assert len(ids)==len(PRESETS)==28 and set(ids)==set(PRESETS) and ids[0]=='custom'
    assert re.fullmatch(CATEGORIES,"gaming") and re.fullmatch(CATEGORIES,"travel")
    assert not re.fullmatch(CATEGORIES,"not_a_category")

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_reports_bans_and_expiration(monkeypatch):
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"aura_admin_ids","9601")
    monkeypatch.setattr(main.settings,"market_moderator_ids","9602")
    monkeypatch.setattr(main.settings,"market_payments_enabled",False)
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    with TestClient(main.app) as c:
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        admin,mod,author,reporter=[auth(u) for u in (9601,9602,9603,9604)]
        def get(path,h):
            r=c.get(path,headers=h);assert r.status_code==200,r.text;return r.json()
        def post(path,h,body=None):
            return c.post(path,headers=h,json=body or {})
        def upload(h):
            return c.post("/api/studio/drawing",params={"title":"Space jewel"},headers=h|{"Content-Type":"image/png"},content=art("#3ad5bd","triangle"))
        assert get("/api/me",admin)["user"]["is_admin"]
        assert not get("/api/me",mod)["user"]["is_admin"]
        assert c.get("/api/admin/users",headers=mod).status_code==403
        assert c.get("/api/admin/reports",headers=reporter).status_code==403
        assert c.get("/api/admin/users").status_code==401
        drawn=upload(author)
        assert drawn.status_code==200,drawn.text
        aid=drawn.json()["asset"]["asset_id"]
        sub=post("/api/creator/draft",author,{"asset_id":aid,"title":"Space jewel","category":"space","rights_confirmed":True})
        assert sub.status_code==200,sub.text
        sid=sub.json()["submission_id"]
        assert post(f"/api/moderation/{sid}/review",admin,{"approve":True}).status_code==200
        assert post("/api/reports",reporter,{"kind":"artwork","submission_id":sid,"message":"Private artwork report"}).status_code==404
        assert post(f"/api/creator/{sid}/publish",author).status_code==200
        market=get("/api/market?category=space",reporter)["items"]
        assert market[0]["price_xtr"]==29 and not market[0]["mine"]
        assert post("/api/reports",author,{"kind":"artwork","submission_id":sid,"message":"My own work"}).status_code==404
        complaint={"kind":"artwork","submission_id":sid,"message":"Potential inappropriate sticker"}
        r=post("/api/reports",reporter,complaint);assert r.status_code==200,r.text
        rid=r.json()["report_id"]
        assert post("/api/reports",reporter,complaint).status_code==409
        assert len(get("/api/reports",author)["items"])==0
        queue=get("/api/admin/reports",admin)
        item=next(x for x in queue["items"] if x["report_id"]==rid)
        assert item["target_user_id"]==9603 and item["reporter_id"]==9604
        action={"mode":"partial","duration_hours":24,"reason":"Test content restriction","report_id":rid}
        assert post("/api/admin/users/9603/restriction",mod,action).status_code==403
        assert post("/api/admin/users/9601/restriction",admin,action).status_code==403
        r=post("/api/admin/users/9603/restriction",admin,action);assert r.status_code==200,r.text
        assert r.json()["mode"]=="partial" and r.json()["expires_at"]
        assert get("/api/me",author)["user"]["restriction"]["mode"]=="partial"
        assert not get("/api/me",author)["features"]["payments"]
        assert c.get(f"/api/assets/{aid}/image",headers=author).status_code==200
        assert upload(author).status_code==200
        assert not any(i["submission_id"]==sid for i in get("/api/market?category=space",reporter)["items"])
        assert c.get(f"/api/market/{sid}/image",headers=reporter).status_code==404
        assert post("/api/guilds/create",author,{"name":"Blocked crew"}).status_code==403
        assert post(f"/api/assets/{aid}/send",author).status_code==403
        assert post("/api/billing/create-invoice",author,{"product_code":"bundle_5_hd"}).status_code==403
        assert post("/api/contests/enter",author,{"submission_id":sid}).status_code==403
        assert post("/api/creator/draft",author,{"asset_id":aid,"title":"New work","category":"music","rights_confirmed":True}).status_code==403
        assert post(f"/api/admin/reports/{rid}/decision",admin,{"status":"resolved","resolution":""}).status_code==400
        assert post(f"/api/admin/reports/{rid}/decision",admin,{"status":"resolved","resolution":"Checked; limited account"}).status_code==200
        assert get("/api/reports",reporter)["items"][0]["status"]=="resolved"
        r=post("/api/admin/users/9603/restriction",admin,{"mode":"full","duration_hours":0,"reason":"Further investigation"})
        assert r.status_code==200 and r.json()["expires_at"] is None
        assert get("/api/me",author)["user"]["restriction"]["mode"]=="full"
        assert c.get("/api/assets",headers=author).status_code==403
        assert upload(author).status_code==403
        assert c.get("/api/creator/status",headers=author).status_code==200
        assert post("/api/reports",author,{"kind":"abuse","message":"not an appeal"}).status_code==403
        assert post("/api/reports",author,{"kind":"appeal","message":"Please reconsider the restriction"}).status_code==200
        assert post("/api/reports",author,{"kind":"appeal","message":"Please reconsider again"}).status_code==409
        assert post("/api/support/ask",author,{"question":"Оспариваю ограничение"}).status_code==200
        assert get("/api/support/history",author)["items"][0]["question"]=="Оспариваю ограничение"
        assert get("/api/support/history",reporter)["items"]==[]
        assert post("/api/support/ask",author,{"question":"   "}).status_code==400
        r=post("/api/admin/users/9603/restriction",admin,{"mode":"none","duration_hours":0,"reason":"Restriction lifted"})
        assert r.status_code==200,r.text
        profile=get("/api/me",author)["user"]
        assert profile["restriction"] is None and not profile["is_frozen"]
        assert len(get("/api/assets",author)["assets"])==1
        assert any(i["submission_id"]==sid for i in get("/api/market?category=space",reporter)["items"])
        assert len(get("/api/admin/users/9603/audit",admin)["items"])==3
        assert get("/api/admin/users?q=9603",admin)["items"][0]["telegram_id"]==9603
        abuse={"kind":"abuse","message":"Reported a user directly","target_user_id":9603}
        rr=post("/api/reports",reporter,abuse)
        assert rr.status_code==200,rr.text
        assert post("/api/reports",reporter,abuse).status_code==409
        assert post("/api/reports",reporter,abuse|{"target_user_id":9604}).status_code==400
        assert any(i["report_id"]==rr.json()["report_id"] and i["target_user_id"]==9603 for i in get("/api/admin/reports",admin)["items"])
        assert post("/api/admin/users/9603/restriction",admin,{"mode":"partial","duration_hours":24,"reason":"Expiry test"}).status_code==200
        async def expire():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE account_restrictions SET expires_at=now()-interval '1 minute' WHERE user_id=9603")
        c.portal.call(expire)
        assert get("/api/me",author)["user"]["restriction"] is None
        assert post("/api/guilds/create",author,{"name":"Restored crew"}).status_code==200


@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_privacy_request_idempotent_and_private(monkeypatch):
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    with TestClient(main.app) as c:
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        a,b=auth(96501),auth(96502)
        path="/api/privacy/request"
        assert c.post(path,json={"kind":"deletion","confirmed":True}).status_code==401
        for value in [False,1,"true"]:
            assert c.post(path,headers=a,json={"kind":"deletion","confirmed":value}).status_code==422
        first=c.post(path,headers=a,json={"kind":"deletion","confirmed":True})
        assert first.status_code==200,first.text
        second=c.post(path,headers=a,json={"kind":"deletion","confirmed":True})
        assert second.status_code==200 and second.json()["existing"]
        ticket=first.json()["ticket_id"]
        assert second.json()["ticket_id"]==ticket
        assert any(x["ticket_id"]==ticket for x in c.get("/api/support/history",headers=a).json()["items"])
        assert not any(x["ticket_id"]==ticket for x in c.get("/api/support/history",headers=b).json()["items"])

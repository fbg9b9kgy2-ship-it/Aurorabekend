import os
import io
import json
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from app import main,growth
from tests.test_market import art
from tests.test_security import signed_init,TOKEN


def test_req_requires_affirmative_rights():
    from pydantic import ValidationError
    for invalid in ({},{"rights_confirmed":False}):
        with pytest.raises(ValidationError):
            growth.PublishIn(**invalid)


@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_growth_and_native_packs(monkeypatch):
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"aura_admin_ids","981501")
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    calls=[]
    async def tg(method,data=None,files=None,missing_ok=False):
        calls.append(method)
        if method=="getMe":
            return {"username":"AuraIA261bot"}
        assert method=="createNewStickerSet"
        assert data["user_id"]=="981502"
        assert data["name"].endswith("_by_AuraIA261bot")
        assert data["title"]=="Test native set"
        assert json.loads(data["stickers"])==[{"sticker":"attach://s0","format":"static","emoji_list":["😂"]}]
        filename,raw,media=files["s0"]
        assert filename.endswith(".webp") and media=="image/webp" and len(raw)<=512*1024
        with Image.open(io.BytesIO(raw)) as im:
            assert im.size==(512,512)
        return True
    monkeypatch.setattr(growth,"pack_bot_call",tg)
    with TestClient(main.app) as c:
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        adm,artist,other=map(auth,[981501,981502,981503])
        for _ in range(2):
            assert c.post("/api/growth/event",headers=artist,json={"event":"template_open"}).status_code==200
        assert c.post("/api/growth/event",headers=artist,json={"event":"pack_published"}).status_code==422
        assert c.get("/api/admin/growth",headers=other).status_code==403
        readiness_path="/api/admin/launch-readiness"
        assert c.get(readiness_path).status_code==401
        assert c.get(readiness_path,headers=other).status_code==403
        snapshot=c.get(readiness_path,headers=adm)
        assert snapshot.status_code==200,snapshot.text
        snap=snapshot.json()
        assert snap["manual_launch_review_required"] is True
        assert snap["flags"]["payments_enabled"] is False
        assert snap["capacity"]["free_daily_cap"]<=5
        assert snap["capacity"]["total_left"]>=0
        assert snap["capacity"]["storage_remaining_bytes"]>=0
        assert snap["counts"]["checkout_pending"]>=snap["counts"]["checkout_stale"]>=0
        assert calls==[]

        before=c.get("/api/admin/growth",headers=adm)
        assert before.status_code==200,before.text
        assert before.json()["template_users"]>=1
        assert c.get("/api/me",headers=artist).status_code==200
        raw=art("#8ce2bd","triangle")
        r=c.post("/api/studio/drawing?title=Growth-test",headers=artist|{"Content-Type":"image/png"},content=raw)
        assert r.status_code==200,r.text
        aid=r.json()["asset"]["asset_id"]
        r=c.post("/api/packs",headers=artist,json={"title":"Test native set","asset_ids":[aid]})
        assert r.status_code==200,r.text
        pid=r.json()["pack_id"]
        path=f"/api/packs/{pid}/publish"
        assert c.post(path,headers=other,json={"rights_confirmed":True}).status_code==404
        assert c.post(path,headers=artist,json={"rights_confirmed":False}).status_code==422
        assert c.post(path,headers=artist,json={"rights_confirmed":True,"emojis":{"11111111-1111-4111-8111-111111111111":"😂"}}).status_code==400
        assert calls==[]
        r=c.post(path,headers=artist,json={"rights_confirmed":True,"emojis":{aid:"😂"}})
        assert r.status_code==200,r.text
        name=r.json()["name"]
        assert r.json()["url"]=="https://t.me/addstickers/"+name
        retry=c.post(path,headers=artist,json={"rights_confirmed":True})
        assert retry.json()==r.json()
        assert calls==["getMe","createNewStickerSet"]
        assert c.get("/api/packs",headers=artist).json()["items"][0]["published_name"]==name
        r2=c.post("/api/studio/drawing?title=Extra",headers=artist|{"Content-Type":"image/png"},content=art("#ea72a1","circle"))
        assert r2.status_code==200,r2.text
        extra=r2.json()["asset"]["asset_id"]
        assert c.post(f"/api/packs/{pid}/add",headers=artist,json={"asset_id":extra}).status_code==409
        assert c.get("/api/packs",headers=artist).json()["items"][0]["publication_status"]=="published"

        after=c.get("/api/admin/growth",headers=adm).json()
        assert after["published_packs"]==before.json()["published_packs"]+1
        assert after["activated"]==before.json()["activated"]+1
        assert after["template_users"]==before.json()["template_users"]


@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_pack_add_owned_only_and_idempotent(monkeypatch):
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    with TestClient(main.app) as c:
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        artist,other=map(auth,[981511,981512])
        def draw(h,color,shape):
            r=c.post("/api/studio/drawing?title=Pack-item",headers=h|{"Content-Type":"image/png"},content=art(color,shape))
            assert r.status_code==200,r.text
            return r.json()["asset"]["asset_id"]
        a=draw(artist,"#d781bc","triangle")
        b=draw(artist,"#4b85df","square")
        foreign=draw(other,"#b6ab32","circle")
        r=c.post("/api/packs",headers=artist,json={"title":"Quick pack","asset_ids":[a]})
        assert r.status_code==200,r.text
        pid=r.json()["pack_id"]
        path=f"/api/packs/{pid}/add"
        assert c.post(path,headers=other,json={"asset_id":foreign}).status_code==404
        assert c.post(path,headers=artist,json={"asset_id":foreign}).status_code==404
        assert c.post(path,headers=artist,json={"asset_id":b}).json()=={"added":True,"asset_count":2}
        assert c.post(path,headers=artist,json={"asset_id":b}).json()=={"added":False,"asset_count":2}
        pack=c.get("/api/packs",headers=artist).json()["items"][0]
        assert pack["asset_ids"]==[a,b] and pack["publication_status"] is None


def test_campaign_allowlist():
    for source in growth.ACQUISITION_CAMPAIGNS:
        assert growth.campaign_source("src_"+source)==source
    for bad in (None,"","src_fake","ref_123","src_telegram_ads;","SRC_beta","src_beta\n"):
        assert growth.campaign_source(bad) is None


@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_first_touch_campaign_is_verified_and_immutable(monkeypatch):
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"aura_admin_ids","984001")
    monkeypatch.setattr(main.settings,"telegram_webhook_secret","staging-campaign-test-secret")
    sent=[]
    async def fake_tg(method,payload,timeout=5):
        assert method=="sendMessage"
        sent.append(payload["chat_id"])
        return True
    monkeypatch.setattr(main,"tg_call",fake_tg)
    with TestClient(main.app) as c:
        def login(uid,start=None,tag="first"):
            extra={"query_id":tag}
            if start is not None:
                extra["start_param"]=start
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid,extra=extra)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        def start(uid,label,authorized=True):
            event_id=uid*10+{"src_community":1,"src_telegram_ads":2,"src_beta":3}[label]
            return c.post("/api/tg/webhook",headers={"X-Telegram-Bot-Api-Secret-Token":main.settings.telegram_webhook_secret if authorized else "bad"},
                          json={"update_id":event_id,"message":{"chat":{"type":"private","id":uid},"from":{"id":uid,"is_bot":False},"text":"/start "+label}})
        assert start(984002,"src_community",False).status_code==403
        assert start(984002,"src_community").status_code==200
        assert start(984002,"src_community").status_code==200 # same Telegram update: no duplicate reply
        assert start(984002,"src_telegram_ads").status_code==200
        adm=login(984001)
        visitor=login(984002)
        login(984002,"src_social","repeat")
        login(984003,"src_creator")
        login(984004,"src_unknown")
        # Existing accounts can't be reattributed by a new start command.
        assert start(984003,"src_beta").status_code==200
        login(984003,"src_beta","repeat")
        async def read():
            async with main.db.acquire() as conn:
                return {r["telegram_id"]:r["acquisition_source"] for r in await conn.fetch(
                    "SELECT telegram_id, acquisition_source FROM users WHERE telegram_id=ANY($1::bigint[])",[984001,984002,984003,984004])}
        assert c.portal.call(read)=={984001:"direct",984002:"community",984003:"creator",984004:"direct"}
        assert c.get("/api/admin/growth",headers=visitor).status_code==403
        result=c.get("/api/admin/growth",headers=adm)
        assert result.status_code==200,result.text
        d=result.json()
        assert set(d["campaigns"])==set(growth.ACQUISITION_CAMPAIGNS)
        stats={r["source"]:r for r in d["sources"]}
        assert stats["community"]["registrations"]>=1 and stats["creator"]["registrations"]>=1
        assert "telegram_id" not in json.dumps(d["sources"])
        assert sent==[984002,984002,984003]


@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_native_pack_recovery_and_preflight(monkeypatch):
    """All Telegram calls are fixtures: success lost on wire, missing set, bad local image."""
    from fastapi import HTTPException
    from uuid import UUID
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    remote_sets={}
    calls=[]
    attempt_count={}
    lost_success_users={"981521"}
    async def fake_tg(method,data=None,files=None,missing_ok=False):
        calls.append(method)
        if method=="getMe":
            return {"username":"AuraIA261bot"}
        name=data["name"]
        if method=="getStickerSet":
            assert missing_ok
            return remote_sets.get(name)
        assert method=="createNewStickerSet"
        attempt_count[name]=attempt_count.get(name,0)+1
        assert files and len(files)==1
        expected="🔥" if data["user_id"]=="981522" else "✨"
        assert json.loads(data["stickers"])[0]["emoji_list"]==[expected]
        # First attempt either succeeds remotely but response is lost, or never arrives.
        if attempt_count[name]==1:
            if data["user_id"] in lost_success_users:
                remote_sets[name]={"name":name,"stickers":[{"file_id":"fixture"}]}
            raise HTTPException(502,"Synthetic Telegram uncertainty")
        remote_sets[name]={"name":name,"stickers":[{"file_id":"fixture"}]}
        return True
    monkeypatch.setattr(growth,"pack_bot_call",fake_tg)
    with TestClient(main.app) as c:
        def setup(uid,color):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            auth={"Authorization":"Bearer "+r.json()["access_token"]}
            r=c.post("/api/studio/drawing?title=Recovery",headers=auth|{"Content-Type":"image/png"},content=art(color,"triangle"))
            assert r.status_code==200,r.text
            aid=r.json()["asset"]["asset_id"]
            r=c.post("/api/packs",headers=auth,json={"title":"BOT recovery fixture","asset_ids":[aid]})
            assert r.status_code==200,r.text
            pid=r.json()["pack_id"]
            return auth,UUID(aid),UUID(pid)
        def publish(auth,pid):
            return c.post(f"/api/packs/{pid}/publish",headers=auth,json={"rights_confirmed":True})
        async def state(pid):
            async with main.db.acquire() as conn:
                row=await conn.fetchrow("SELECT status,name FROM pack_publications WHERE pack_id=$1",pid)
                return dict(row) if row else None
        async def age(pid,aid=None):
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE pack_publications SET updated_at=now()-interval '91 seconds' WHERE pack_id=$1",pid)
                if aid:
                    # Existing entitlement changed; remote name must still reconcile.
                    await conn.execute("UPDATE assets SET is_watermarked=true WHERE asset_id=$1",aid)
        auth,aid,pid=setup(981521,"#5869d1")
        with monkeypatch.context() as m:
            def bad_image(_):
                raise ValueError("Synthetic encoding failure")
            m.setattr(growth,"telegram_sticker",bad_image)
            assert publish(auth,pid).status_code==422
        assert c.portal.call(state,pid) is None
        assert calls==["getMe"]  # no remote create and no reserved publication slot
        assert publish(auth,pid).status_code==502
        pending=c.portal.call(state,pid)
        assert pending["status"]=="pending"
        assert c.post(f"/api/packs/{pid}/remove",headers=auth,json={}).status_code==409
        c.portal.call(age,pid,aid)
        r=publish(auth,pid)
        assert r.status_code==200,r.text
        assert r.json()["name"]==pending["name"]
        assert attempt_count[pending["name"]]==1
        assert c.portal.call(state,pid)["status"]=="published"

        # A genuinely missing external set can be retried once using unchanged bytes.
        auth2,aid2,pid2=setup(981522,"#91c7c3")
        assert c.post(f"/api/packs/{pid2}/publish",headers=auth2,json={"rights_confirmed":True,"emojis":{str(aid2):"🔥"}}).status_code==502
        pending2=c.portal.call(state,pid2)
        assert publish(auth2,pid2).status_code==409  # fresh lease, no repeat request
        assert attempt_count[pending2["name"]]==1
        c.portal.call(age,pid2)
        r=publish(auth2,pid2)
        assert r.status_code==200,r.text
        assert attempt_count[pending2["name"]]==2
        assert r.json()["url"]=="https://t.me/addstickers/"+pending2["name"]


def test_pack_emoji_snapshot_and_validation():
    from pydantic import ValidationError
    from uuid import UUID
    aid=UUID("11111111-1111-4111-8111-111111111111")
    hash_="a"*64
    assert growth.pack_snapshot(hash_,["✨"])==hash_
    assert growth.snapshot_emojis(hash_,1)==["✨"]
    snapshot=growth.pack_snapshot(hash_,["🔥","😂"])
    assert growth.snapshot_emojis(snapshot,2)==["🔥","😂"]
    assert growth.PublishIn(rights_confirmed=True,emojis={aid:"❤️"}).emojis[aid]=="❤️"
    with pytest.raises(ValidationError):
        growth.PublishIn(rights_confirmed=True,emojis={aid:"unsupported"})

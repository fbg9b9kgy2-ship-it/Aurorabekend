import os
import pytest
from fastapi.testclient import TestClient
from app import main
from app.images import CHARACTER_EMOTIONS, prepare_sticker
from tests.test_market import art
from tests.test_security import signed_init, TOKEN

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_character_reference_ownership_pack_and_shared_quota(monkeypatch):
    for key,value in {"bot_token":TOKEN,"image_generation_enabled":True,"image_edit_enabled":True,
                      "cloudflare_account_id":"0"*32,"cloudflare_api_token":"fake-only","image_total_limit":3,
                      "image_daily_global_limit":5,"payments_enabled":False,"market_payments_enabled":False,
                      "aura_admin_ids":"97601"}.items():
        monkeypatch.setattr(main.settings,key,value)
    src=art("#ee99aa","triangle")
    pngs=prepare_sticker(src)
    calls=[]
    async def fake_edit(ref,mode,prompt):
        calls.append((ref,mode,prompt))
        if prompt==CHARACTER_EMOTIONS["sad"][1]:
            raise RuntimeError("mock provider error")
        return pngs
    monkeypatch.setattr(main,"edit_image",fake_edit)
    with TestClient(main.app) as c:
        async def reset():
            async with main.db.acquire() as conn:
                await conn.execute("DELETE FROM image_attempts")
        c.portal.call(reset)
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        a,b=auth(97601),auth(97602)
        def post(path,h,body):
            return c.post(path,headers=h,json=body)
        def get(path,h):
            r=c.get(path,headers=h);assert r.status_code==200,r.text
            return r.json()
        def create_pack(h):
            r=c.post("/api/studio/drawing",params={"title":"Character original"},headers=h|{"Content-Type":"image/png"},content=src)
            assert r.status_code==200,r.text
            aid=r.json()["asset"]["asset_id"]
            r=post("/api/packs",h,{"title":"Character pack","asset_ids":[aid]})
            assert r.status_code==200,r.text
            return r.json()["pack_id"],aid
        pid,aid=create_pack(a)
        other_pid,_=create_pack(b)
        body={"pack_id":pid,"emotion":"joy","consent":True}
        path="/api/studio/character"
        assert c.post(path,json=body).status_code==401
        assert post(path,a,body|{"consent":False}).status_code==422
        assert post(path,a,body|{"emotion":"unknown"}).status_code==422
        assert post(path,b,body).status_code==404
        assert post(path,a,body|{"pack_id":other_pid}).status_code==404
        assert not calls
        assert get("/api/me",a)["user"]["photo_quota_left"]==1
        r=post(path,a,body)
        assert r.status_code==200,r.text
        result=r.json()
        vid=result["asset"]["asset_id"]
        assert result["pack_added"] and result["asset"]["is_watermarked"]
        assert result["asset"]["preset_code"]=="character_joy"
        assert calls[0][1:]==("character",CHARACTER_EMOTIONS["joy"][1])
        assert calls[0][0].startswith(b"\xff\xd8")
        assert get("/api/packs",a)["items"][0]["asset_ids"]==[aid,vid]
        assert c.get(result["asset"]["preview_url"],headers=b).status_code==404
        assert c.get(result["asset"]["preview_url"],headers=a).content==pngs[1]
        assert get("/api/me",a)["user"]["photo_quota_left"]==0
        assert get("/api/me",a)["user"]["free_quota_left"]==1
        assert post(path,a,body).status_code==403
        # A failed provider attempt restores the user's quota, not the common attempt budget.
        assert post(path,b,{"pack_id":other_pid,"emotion":"sad","consent":True}).status_code==502
        assert len(get("/api/packs",b)["items"][0]["asset_ids"])==1
        assert get("/api/me",b)["user"]["photo_quota_left"]==1
        monkeypatch.setattr(main.settings,"image_total_limit",2)
        assert post(path,b,{"pack_id":other_pid,"emotion":"thanks","consent":True}).status_code==429
        assert get("/api/me",b)["user"]["photo_quota_left"]==1
        assert len(calls)==2
        # Admin reads actual provider attempt states and the configured caps; no invented USD values.
        dashboard=get("/api/admin/overview",a)
        assert dashboard["ai_total"]==2 and dashboard["ai_completed"]==1 and dashboard["ai_failed"]==1
        assert dashboard["ai_total_cap"]==2 and dashboard["payments_enabled"] is False
        assert c.get("/api/admin/overview",headers=b).status_code==403
        # A prepared/published Telegram pack is immutable, even via the character endpoint.
        from uuid import UUID
        async def mark_publishing(pack, uid):
            async with main.db.acquire() as conn:
                await conn.execute("INSERT INTO pack_publications(pack_id,owner_id,name,fingerprint) VALUES($1,$2,$3,'test')",
                                   UUID(pack),uid,"test_"+pack.replace("-",""))
        c.portal.call(mark_publishing,other_pid,97602)
        assert post(path,b,{"pack_id":other_pid,"emotion":"love","consent":True}).status_code==409
        assert len(calls)==2
        assert get("/api/me",b)["user"]["photo_quota_left"]==1
        # Publication can begin while a provider call is in flight. Preserve its image,
        # but never mutate the now-locked pack.
        d=auth(97603)
        late_pid,late_aid=create_pack(d)
        monkeypatch.setattr(main.settings,"image_total_limit",3)
        async def publish_during_edit(ref,mode,prompt):
            await mark_publishing(late_pid,97603)
            return pngs
        monkeypatch.setattr(main,"edit_image",publish_during_edit)
        r=post(path,d,{"pack_id":late_pid,"emotion":"joy","consent":True})
        assert r.status_code==200,r.text
        assert r.json()["pack_added"] is False
        assert get("/api/packs",d)["items"][0]["asset_ids"]==[late_aid]
        assert c.get(r.json()["asset"]["preview_url"],headers=d).status_code==200

def test_character_prompt_modes_and_restrictions():
    from app.images import PHOTO_MODES
    from app.admin import allowed_action
    assert len(CHARACTER_EMOTIONS)==8
    assert "SAME original character" in PHOTO_MODES["character"]
    assert not allowed_action("partial","POST","/api/studio/character")
    assert not allowed_action("full","POST","/api/studio/character")

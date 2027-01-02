import os
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from app import main
from app.community import drop_art
from tests.test_security import signed_init, TOKEN

def test_collectible_art():
    for code in ("genesis_crystal", "raid_guardian"):
        png=drop_art(code)
        with Image.open(BytesIO(png)) as im:
            assert im.size==(512,512) and im.mode=="RGBA"
        assert len(main.telegram_sticker(png))<=512*1024
    assert drop_art("genesis_crystal") != drop_art("raid_guardian")

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration services")
def test_community_real_state(monkeypatch):
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    sent=[]
    async def fake_send(uid,webp):
        sent.append((uid,webp))
    monkeypatch.setattr(main,"send_sticker_to_chat",fake_send)
    with TestClient(main.app) as c:
        def login(uid):
            s=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert s.status_code==200,s.text
            return {"Authorization":"Bearer "+s.json()["access_token"]}
        a,b,d,e=[login(u) for u in (8101,8102,8103,8104)]
        def p(path,headers,body=None):
            return c.post(path,headers=headers,json=body or {})
        def state(auth):
            r=c.get("/api/community",headers=auth)
            assert r.status_code==200,r.text
            return r.json()
        assert c.get("/api/community").status_code==401
        assert p("/api/guilds/create",a,{"name":"<script>"}).status_code==400
        assert p("/api/guilds/create",a,{"name":"___"}).status_code==400
        assert p("/api/guilds/create",a,{"name":"Test Crew"}).status_code==200
        g=state(a)["guild"]
        assert g["member_count"]==1 and g["xp"]==0 and g["is_owner"]
        assert "invite_code" not in state(e)["leaderboard"][0]
        assert p("/api/guilds/create",a,{"name":"Other Crew"}).status_code==409
        assert p("/api/guilds/create",b,{"name":"test crew"}).status_code==409
        assert p("/api/guilds/join",b,{"code":"000000000000"}).status_code==404
        for member in (b,d):
            assert p("/api/guilds/join",member,{"code":g["invite_code"]}).status_code==200
        assert state(b)["guild"]["member_count"]==3
        assert len(state(b)["guild"]["members"])==3
        assert p("/api/guilds/invite/rotate",b).status_code==403
        old_code=g["invite_code"]
        rotated=p("/api/guilds/invite/rotate",a)
        assert rotated.status_code==200 and rotated.json()["invite_code"]!=old_code
        assert state(b)["guild"]["invite_code"]==rotated.json()["invite_code"]
        assert p("/api/guilds/leave",a).status_code==409
        assert p("/api/drops/raid_guardian/claim",a).status_code==403
        assert p("/api/raids/contribute",a).status_code==200
        assert p("/api/raids/contribute",a).status_code==409
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda auth:p("/api/raids/contribute",auth),[b,d]))
        assert all(r.status_code==200 for r in results)
        g=state(a)["guild"]
        assert g["raid"]["completed"] and g["wins"]==1 and g["xp"]==60
        assert p("/api/drops/raid_guardian/claim",a).status_code==200
        assert p("/api/drops/raid_guardian/claim",e).status_code==403
        assert p("/api/drops/raid_guardian/send",e).status_code==403
        assert p("/api/drops/raid_guardian/send",a,{"chat_id":8104}).status_code==200
        assert sent[-1][0]==8101
        assert p("/api/guilds/leave",b).status_code==200
        assert p("/api/guilds/create",b,{"name":"Second Crew"}).status_code==200
        assert p("/api/raids/contribute",b).status_code==409
        # Force two available editions in the disposable integration DB; race for them.
        async def small_catalog():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE drop_catalog SET quantity=2 WHERE code='genesis_crystal'")
        c.portal.call(small_catalog)
        with ThreadPoolExecutor(max_workers=3) as pool:
            claims=list(pool.map(lambda auth:p("/api/drops/genesis_crystal/claim",auth),[a,b,e]))
        assert sorted(r.status_code for r in claims)==[200,200,409]
        serials=sorted(r.json()["serial"] for r in claims if r.status_code==200)
        assert serials==[1,2]
        for auth,r in zip([a,b,e],claims):
            if r.status_code==200:
                assert p("/api/drops/genesis_crystal/claim",auth).json()==r.json()
        assert state(d)["drops"][0]["remaining"]==0
        assert c.get("/api/drops/genesis_crystal/image",headers=a).headers["content-type"]=="image/png"

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration services")
def test_migrate_old_watermark(monkeypatch):
    from app.migrate import migrate
    from app.images import watermark_png
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    original=drop_art("genesis_crystal")
    with TestClient(main.app) as c:
        async def old_asset():
            async with main.db.acquire() as conn:
                await conn.execute("INSERT INTO users(telegram_id) VALUES(8199) ON CONFLICT DO NOTHING")
                return await conn.fetchval("""INSERT INTO assets(owner_id,preset_code,prompt,clean_png,preview_png,preview_version)
                    VALUES(8199,'cyber_cat','old', $1,$1,1) RETURNING asset_id""",original)
        aid=c.portal.call(old_asset)
        c.portal.call(migrate)
        async def read():
            async with main.db.acquire() as conn:
                return await conn.fetchrow("SELECT clean_png,preview_png,preview_version,is_watermarked FROM assets WHERE asset_id=$1",aid)
        r=c.portal.call(read)
        assert r["clean_png"]==original and r["preview_png"]==watermark_png(original)
        assert r["preview_version"]==3 and r["is_watermarked"]
        c.portal.call(migrate)
        assert c.portal.call(read)==r

import os
import base64
from io import BytesIO
import pytest
from PIL import Image
from fastapi.testclient import TestClient
from app import main
from app.images import prepare_sticker
from app.admin import allowed_action
from tests.test_security import signed_init,TOKEN


def test_edit_ban_policy():
    assert allowed_action("partial","POST","/api/studio/edit")
    assert not allowed_action("full","POST","/api/studio/edit")


@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_photo_edit_quota_privacy_and_failure(monkeypatch):
    settings=main.settings
    for key,value in {"bot_token":TOKEN,"image_generation_enabled":True,"image_edit_enabled":True,
                      "cloudflare_account_id":"0"*32,"cloudflare_api_token":"fake-only","image_total_limit":3,
                      "image_daily_global_limit":5,"payments_enabled":False,"market_payments_enabled":False}.items():
        monkeypatch.setattr(settings,key,value)
    file=BytesIO()
    Image.new("RGBA",(512,512),(10,40,100,255)).save(file,format="PNG")
    src=file.getvalue()
    pngs=prepare_sticker(src)
    calls=[]
    async def edit(reference,mode,prompt):
        calls.append((reference,mode,prompt))
        if prompt=="fail":
            raise RuntimeError("test provider failure")
        return pngs
    monkeypatch.setattr(main,"edit_image",edit)
    text_calls=[]
    async def generate(*args):
        text_calls.append(args)
        return pngs
    monkeypatch.setattr(main,"generate_image",generate)
    with TestClient(main.app) as c:
        async def reset():
            async with main.db.acquire() as conn:
                await conn.execute("DELETE FROM image_attempts")
        c.portal.call(reset)
        def auth(uid):
            response=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert response.status_code==200,response.text
            return {"Authorization":"Bearer "+response.json()["access_token"]}
        a,b,third=auth(88701),auth(88702),auth(88703)
        def me(h):return c.get("/api/me",headers=h).json()
        body={"mode":"custom","prompt":"add cosmic colors","image_png":base64.b64encode(src).decode(),"consent":True}
        assert me(a)["features"]["photo_edit_available"]
        assert c.post("/api/studio/edit",json=body).status_code==401
        assert c.post("/api/studio/edit",json=body|{"consent":False},headers=a).status_code==422
        assert c.post("/api/studio/edit",json=body|{"prompt":""},headers=a).status_code==400
        assert c.post("/api/studio/edit",json=body|{"image_png":"!!!"},headers=a).status_code==400
        monkeypatch.setattr(settings,"image_edit_enabled",False)
        assert c.post("/api/studio/edit",json=body,headers=a).status_code==503
        monkeypatch.setattr(settings,"image_edit_enabled",True)
        assert not calls and me(a)["user"]["free_quota_left"]==1
        # The reported regression: standard generation consumed the last normal credit,
        # but an independent photo edit remains available under the same global budget.
        assert c.post("/api/studio/generate",json={"prompt":"cat","consent":True},headers=a).status_code==200
        assert me(a)["user"]["free_quota_left"]==0
        assert me(a)["user"]["photo_quota_left"]==1
        r=c.post("/api/studio/edit",json=body,headers=a)
        assert r.status_code==200,r.text
        asset=r.json()["asset"]
        assert asset["preset_code"]=="photo_custom" and asset["is_watermarked"]
        assert me(a)["user"]["free_quota_left"]==0
        assert me(a)["user"]["photo_quota_left"]==0
        assert c.get(asset["preview_url"],headers=a).content==pngs[1]
        assert c.get(asset["preview_url"],headers=b).status_code==404
        export_path=f'/api/assets/{asset["asset_id"]}/export?format=webp'
        assert c.get(export_path).status_code==401
        assert c.get(export_path,headers=b).status_code==404
        exported=c.get(export_path,headers=a)
        assert exported.status_code==200 and exported.headers["content-type"]=="image/webp"
        assert len(exported.content)<=100000
        assert c.post("/api/studio/edit",json=body,headers=a).status_code==403
        assert c.post("/api/studio/edit",json=body|{"prompt":"fail"},headers=b).status_code==502
        assert me(b)["user"]["free_quota_left"]==1
        assert me(b)["user"]["photo_quota_left"]==1
        assert not me(third)["features"]["photo_edit_available"]
        assert c.post("/api/studio/generate",json={"prompt":"cat","consent":True},headers=third).status_code==429
        assert c.post("/api/studio/edit",json=body,headers=third).status_code==429
        assert me(third)["user"]["free_quota_left"]==1 and me(third)["user"]["photo_quota_left"]==1
        assert len(calls)==2 and len(text_calls)==1
        assert me(third)["features"]["ai_budget_status"]=="total"
        async def age_photo_quota():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE users SET photo_quota_date=photo_quota_date-1 WHERE telegram_id=88701")
        c.portal.call(age_photo_quota)
        assert me(a)["user"]["photo_quota_left"]==1 and me(a)["user"]["free_quota_left"]==0
        assert c.post("/api/studio/edit",content=iter([b'x'*800000,b'y'*800000]),headers=a).status_code==413

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_interrupted_job_restores_only_personal_quota_once(monkeypatch):
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    with TestClient(main.app) as c:
        session=c.post("/api/auth/session",json={"init_data":signed_init(uid=88750)})
        assert session.status_code==200,session.text
        auth={"Authorization":"Bearer "+session.json()["access_token"]}
        async def interrupted():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE users SET free_quota_left=0,photo_quota_left=0 WHERE telegram_id=88750")
                await conn.execute("""INSERT INTO image_attempts(owner_id,quota_kind,quota_day,state,created_at)
                    VALUES(88750,'photo',(now() AT TIME ZONE 'UTC')::date,'running',now()-interval '4 minutes'),
                    (88750,'text',(now() AT TIME ZONE 'UTC')::date,'running',now()-interval '4 minutes')""")
        c.portal.call(interrupted)
        for _ in range(2):
            r=c.get("/api/me",headers=auth)
            assert r.status_code==200,r.text
            assert r.json()["user"]["free_quota_left"]==1 and r.json()["user"]["photo_quota_left"]==1
        async def counted():
            async with main.db.acquire() as conn:
                return await conn.fetchval("SELECT count(*) FROM image_attempts WHERE owner_id=88750 AND state='abandoned'")
        assert c.portal.call(counted)==2

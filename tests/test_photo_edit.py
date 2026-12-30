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
                      "cloudflare_account_id":"0"*32,"cloudflare_api_token":"fake-only","image_total_limit":2,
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
    async def unexpected(*args):
        raise AssertionError("Text generation must not reach provider after budget exhaustion")
    monkeypatch.setattr(main,"generate_image",unexpected)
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
        r=c.post("/api/studio/edit",json=body,headers=a)
        assert r.status_code==200,r.text
        asset=r.json()["asset"]
        assert asset["preset_code"]=="photo_custom" and asset["is_watermarked"]
        assert me(a)["user"]["free_quota_left"]==0
        assert c.get(asset["preview_url"],headers=a).content==pngs[1]
        assert c.get(asset["preview_url"],headers=b).status_code==404
        assert c.post("/api/studio/generate",json={"prompt":"cat"},headers=a).status_code==403
        assert c.post("/api/studio/edit",json=body|{"prompt":"fail"},headers=b).status_code==502
        assert me(b)["user"]["free_quota_left"]==1
        assert not me(third)["features"]["photo_edit_available"]
        assert c.post("/api/studio/generate",json={"prompt":"cat"},headers=third).status_code==429
        assert c.post("/api/studio/edit",json=body,headers=third).status_code==429
        assert me(third)["user"]["free_quota_left"]==1 and len(calls)==2
        assert c.post("/api/studio/edit",content=iter([b'x'*800000,b'y'*800000]),headers=a).status_code==413

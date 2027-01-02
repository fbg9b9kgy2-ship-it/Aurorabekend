import os
import io
import zipfile
from datetime import date
import pytest
from fastapi.testclient import TestClient
from app import main
from app.engagement import PUZZLES
from tests.test_market import art
from tests.test_security import signed_init,TOKEN

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_v210_engagement_end_to_end(monkeypatch):
    for key,value in {"bot_token":TOKEN,"telegram_webhook_secret":"test-v210-secret-123456789012345678","aura_admin_ids":"99801",
                      "market_moderator_ids":"99801","payments_enabled":False,"market_payments_enabled":False}.items():
        monkeypatch.setattr(main.settings,key,value)
    sent=[]
    async def fake_tg(method,payload):
        if method=="sendMessage": sent.append(payload)
        return True
    monkeypatch.setattr(main,"tg_call",fake_tg)
    with TestClient(main.app) as c:
        def auth(uid):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        def get(path,h):
            r=c.get(path,headers=h);assert r.status_code==200,r.text;return r.json()
        def post(path,h,d=None):return c.post(path,headers=h,json=d or {})
        admin,author,buyer=map(auth,[99801,99802,99803])
        # A real, verified /start webhook binds only a new account, without provider calls.
        wh={"X-Telegram-Bot-Api-Secret-Token":main.settings.telegram_webhook_secret}
        w=post("/api/tg/webhook",wh,{"update_id":998100,"message":{"chat":{"type":"private","id":99804},"from":{"id":99804,"is_bot":False},"text":"/start ref_99802"}})
        assert w.status_code==200,w.text
        friend=auth(99804)
        monkeypatch.setattr(main.settings,"public_base_url",main.STAGING_BASE)
        assert get("/api/creator/analytics",author)["referrals"]==1
        def upload(h,color,shape):
            r=c.post("/api/studio/drawing",params={"title":"Original work"},headers=h|{"Content-Type":"image/png"},content=art(color,shape))
            assert r.status_code==200,r.text
            return r.json()["asset"]["asset_id"]
        aid=upload(author,"#a8e730","triangle")
        aid2=upload(author,"#af80c1","square")
        def approve(aid,title,category):
            r=post("/api/creator/draft",author,{"asset_id":aid,"title":title,"category":category,"rights_confirmed":True})
            assert r.status_code==200,r.text
            sid=r.json()["submission_id"]
            assert post(f"/api/moderation/{sid}/review",admin,{"approve":True}).status_code==200
            assert post(f"/api/market/{sid}/like",buyer,{"enabled":True}).status_code==404
            assert post(f"/api/market/{sid}/favorite",buyer,{"enabled":True}).status_code==404
            assert post(f"/api/market/{sid}/view",buyer).status_code==404
            assert not get(f"/api/market?scope=public&listing={sid}",author)["items"]
            assert post(f"/api/creator/{sid}/publish",author).status_code==200
            return sid
        sid=approve(aid,"V210 triangle","abstract")
        sid2=approve(aid2,"V210 square","abstract")
        r=get("/api/market?q=V210",buyer)
        item=next(x for x in r["items"] if x["submission_id"]==sid)
        assert "perceptual_hash" not in item
        key=item["creator_key"]
        # Exact shared listing lookup is public-only, with no Telegram ID in URLs.
        assert get(f"/api/market?scope=public&listing={sid}",buyer)["items"][0]["submission_id"]==sid
        assert get(f"/api/market?scope=public&author={key}",buyer)["items"]
        def launch(uid,update,payload):
            r=post("/api/tg/webhook",wh,{"update_id":update,"message":{"chat":{"type":"private","id":uid},"from":{"id":uid,"is_bot":False},"text":"/start "+payload}})
            assert r.status_code==200,r.text
            return sent[-1]["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        assert launch(991255,991255001,"work_"+sid)==main.STAGING_MENU_URL+"?share=work_"+sid
        assert launch(991255,991255002,"creator_"+key)==main.STAGING_MENU_URL+"?share=creator_"+key
        assert launch(991255,991255003,"work_00000000-0000-0000-0000-000000000000")==main.STAGING_MENU_URL
        assert launch(991256,991256001,"refkey_"+key)==main.STAGING_MENU_URL
        auth(991256)
        assert get("/api/creator/analytics",author)["referrals"]==2
        assert get("/api/me",author)["user"]["creator_key"]==key
        # Likes and favorites are independent, idempotent, and never change XTR price.
        assert c.post(f"/api/market/{sid}/like",json={"enabled":True}).status_code==401
        assert post(f"/api/market/{sid}/like",author,{"enabled":True}).status_code==404
        for _ in range(2):
            liked=post(f"/api/market/{sid}/like",buyer,{"enabled":True})
            assert liked.status_code==200 and liked.json()=={"enabled":True,"likes":1}
        actual=next(x for x in get("/api/market?q=V210",buyer)["items"] if x["submission_id"]==sid)
        assert actual["liked"] and actual["likes"]==1 and not actual["favorite"]
        assert actual["price_xtr"]==item["price_xtr"] and actual["price_sales"]==item["price_sales"]==0
        assert get("/api/market?scope=liked",buyer)["items"][0]["submission_id"]==sid
        assert not get("/api/market?scope=liked",friend)["items"]
        page=get("/api/market?q=V210&limit=1",buyer)
        assert len(page["items"])==1 and page["has_more"]
        assert len(get("/api/market?q=V210&limit=1&offset=1",buyer)["items"])==1
        assert c.get("/api/market?limit=25",headers=buyer).status_code==400

        assert post(f"/api/market/{sid}/favorite",author,{"enabled":True}).status_code==404
        for _ in range(2):
            assert post(f"/api/market/{sid}/favorite",buyer,{"enabled":True}).status_code==200
            assert post(f"/api/market/{sid}/view",buyer).status_code==200
        assert post(f"/api/creators/{key}/follow",buyer,{"enabled":True}).status_code==200
        assert post(f"/api/creators/{key}/follow",author,{"enabled":True}).status_code==404
        assert get("/api/market?scope=favorite",buyer)["items"][0]["submission_id"]==sid
        assert post(f"/api/market/{sid}/like",buyer,{"enabled":False}).json()=={"enabled":False,"likes":0}
        assert not get("/api/market?scope=liked",buyer)["items"]
        assert get("/api/market?scope=favorite",buyer)["items"][0]["submission_id"]==sid
        assert post(f"/api/market/{sid}/like",buyer,{"enabled":True}).json()["likes"]==1
        assert {x["submission_id"] for x in get("/api/market?scope=following",buyer)["items"]}=={sid,sid2}
        assert get("/api/market?q=V210&sort=popular",buyer)["items"][0]["submission_id"]==sid
        assert get(f"/api/market?author={key}&similar={sid}",buyer)["items"][0]["submission_id"]==sid2
        stats=get("/api/creator/analytics",author)
        assert stats["followers"]==1 and next(x for x in stats["items"] if x["submission_id"]==sid)["views"]==1
        assert next(x for x in stats["items"] if x["submission_id"]==sid)["favorites"]==1
        assert next(x for x in stats["items"] if x["submission_id"]==sid)["likes"]==1
        # Public profile reactions and reposts use separate counters and no private ID.
        profile=f"/api/creators/{key}/profile"
        pl=f"/api/creators/{key}/like"
        rp=f"/api/market/{sid}/repost"
        assert c.get(profile).status_code==401
        p=get(profile,buyer)
        assert p["work_count"]==2 and p["followers"]==1 and p["following"] and not p["mine"]
        assert "telegram_id" not in p and "owner_id" not in p
        assert get(profile,author)["mine"]
        assert post(pl,author,{"enabled":True}).status_code==404
        assert post(rp,author,{"enabled":True}).status_code==404
        for _ in range(2):
            assert post(pl,buyer,{"enabled":True}).json()=={"enabled":True,"profile_likes":1}
            assert post(rp,buyer,{"enabled":True}).json()=={"enabled":True,"reposts":1}
        assert get(profile,buyer)["liked"]
        assert get("/api/creator/analytics",author)["profile_likes"]==1
        item=get("/api/market?scope=reposted",buyer)["items"][0]
        assert item["submission_id"]==sid and item["reposted"] and item["reposts"]==1 and item["price_xtr"]==actual["price_xtr"]
        assert post(pl,buyer,{"enabled":False}).json()=={"enabled":False,"profile_likes":0}
        assert post(rp,buyer,{"enabled":False}).json()=={"enabled":False,"reposts":0}
        assert not get("/api/market?scope=reposted",buyer)["items"]
        assert post(pl,buyer,{"enabled":True}).status_code==200
        assert post(rp,buyer,{"enabled":True}).status_code==200
        # Another author reposts the original; their follower sees it without following the original author.
        basset=upload(buyer,"#ff7441","circle")
        draft=post("/api/creator/draft",buyer,{"asset_id":basset,"title":"V255 orange circle","category":"abstract","rights_confirmed":True})
        assert draft.status_code==200,draft.text
        bsid=draft.json()["submission_id"]
        review=post(f"/api/moderation/{bsid}/review",admin,{"approve":True,"reason":"QA: distinct synthetic source; similarity manually reviewed"})
        assert review.status_code==200,review.text
        assert post(f"/api/creator/{bsid}/publish",buyer).status_code==200
        bkey=get("/api/market?scope=mine",buyer)["items"][0]["creator_key"]
        assert post(f"/api/creators/{bkey}/follow",friend,{"enabled":True}).status_code==200
        shared=next(x for x in get("/api/market?scope=following",friend)["items"] if x["submission_id"]==sid)
        assert shared["from_followed_repost"] and shared["creator_key"]==key and not shared["following"]
        assert post("/api/packs",buyer,{"title":"Foreign","asset_ids":[aid]}).status_code==404
        assert post("/api/packs",author,{"title":"Repeated","asset_ids":[aid,aid]}).status_code==400
        pack=post("/api/packs",author,{"title":"My pack","asset_ids":[aid,aid2]})
        assert pack.status_code==200,pack.text
        pid=pack.json()["pack_id"]
        assert c.get(f"/api/packs/{pid}/download",headers=buyer).status_code==404
        blob=c.get(f"/api/packs/{pid}/download",headers=author)
        assert blob.status_code==200,blob.text[:100] if blob.status_code!=200 else ""
        with zipfile.ZipFile(io.BytesIO(blob.content)) as z:
            assert z.namelist()==["aura-01.png","aura-02.png"]
            assert z.read("aura-01.png")==c.get(f"/api/assets/{aid}/image",headers=author).content
        assert post(f"/api/packs/{pid}/remove",author).status_code==200
        assert len(get("/api/assets",author)["assets"])==2
        game=get("/api/games/emoji",buyer)
        assert game["solution"] is None
        answer=PUZZLES[date.fromisoformat(game["day"]).toordinal()%len(PUZZLES)][2]
        assert post("/api/games/emoji",buyer,{"day":game["day"],"answer":answer}).json()["correct"]
        assert post("/api/games/emoji",buyer,{"day":game["day"],"answer":answer}).status_code==409
        assert get("/api/activity",buyer)["stats"]["puzzles"]==1
        assert get("/api/activity",author)["stats"]["assets"]==2
        ticket=post("/api/support/ask",buyer,{"question":"Помогите с тестом"}).json()["ticket_id"]
        assert c.get("/api/admin/support",headers=buyer).status_code==403
        assert post(f"/api/admin/support/{ticket}/reply",buyer,{"reply":"Not allowed"}).status_code==403
        assert post(f"/api/admin/support/{ticket}/reply",admin,{"reply":"Ответ администратора"}).status_code==200
        assert post(f"/api/admin/support/{ticket}/reply",admin,{"reply":"Duplicate"}).status_code==409
        assert get("/api/support/history",buyer)["items"][0]["operator_reply"]=="Ответ администратора"
        assert get("/api/support/history",friend)["items"]==[]
        req=post("/api/brands",author,{"brand":"Test brand","kind":"pack","brief":"Create original brand stickers"})
        assert req.status_code==200,req.text
        rid=req.json()["request_id"]
        assert get("/api/brands",buyer)["items"]==[]
        assert c.get("/api/admin/brands",headers=author).status_code==403
        assert post(f"/api/admin/brands/{rid}/review",admin,{"status":"reviewed","reply":"Received for review"}).status_code==200
        assert get("/api/brands",author)["items"][0]["reply"]=="Received for review"
        assert c.get("/api/admin/overview",headers=buyer).status_code==403
        assert get("/api/admin/overview",admin)["users"]>=4
        assert post("/api/guilds/create",author,{"name":"V210 Crew"}).status_code==200
        g=get("/api/community",author)["guild"]
        assert post("/api/guilds/join",buyer,{"code":g["invite_code"]}).status_code==200
        member=next(x for x in get("/api/community",author)["guild"]["members"] if not x["mine"])
        assert post("/api/guilds/transfer",buyer,{"member_key":key}).status_code==403
        assert post("/api/guilds/transfer",author,{"member_key":member["creator_key"]}).status_code==200
        assert get("/api/community",buyer)["guild"]["is_owner"]
        assert not get("/api/community",author)["guild"]["is_owner"]
        assert post("/api/admin/users/99803/restriction",admin,{"mode":"partial","duration_hours":24,"reason":"Test restriction"}).status_code==200
        assert post(f"/api/market/{sid}/favorite",buyer,{"enabled":False}).status_code==403
        assert post(f"/api/market/{sid}/like",buyer,{"enabled":True}).status_code==403
        blocked_likes=next(x for x in get("/api/market?q=V210",friend)["items"] if x["submission_id"]==sid)
        assert blocked_likes["likes"]==0 and blocked_likes["reposts"]==0
        assert get(profile,friend)["profile_likes"]==0
        assert post(pl,buyer,{"enabled":True}).status_code==403
        assert post(rp,buyer,{"enabled":True}).status_code==403
        assert not any(x["submission_id"]==sid for x in get("/api/market?scope=following",friend)["items"])
        assert not get(f"/api/market?scope=public&listing={bsid}",buyer)["items"]

import os
from io import BytesIO
from uuid import UUID
from concurrent.futures import ThreadPoolExecutor
import pytest
from PIL import Image, ImageDraw
from fastapi.testclient import TestClient
from app import main
from app.market import split_sale, fingerprints, normalize_drawing, QUIZ
from tests.test_security import signed_init,TOKEN

def art(color="#bd4ade", shape="circle"):
    im=Image.new("RGBA",(512,512))
    d=ImageDraw.Draw(im)
    if shape=="circle":
        d.ellipse((40,70,470,440),fill=color)
        d.ellipse((110,150,170,210),fill="white")
        d.ellipse((340,150,400,210),fill="white")
    else:
        d.polygon([(256,35),(460,440),(52,440)],fill=color)
        d.rectangle((200,230,310,290),fill="white")
    b=BytesIO();im.save(b,format="PNG")
    return b.getvalue()

def test_drawing_canonical_and_split():
    clean,preview,digest=normalize_drawing(art())
    assert clean!=preview and len(digest)==64
    assert fingerprints(clean)[0]==digest
    for has_ref in (True,False):
        result=split_sale(49,has_ref)
        assert sum(result.values())==4900 and result["author_cents"]==1225
        assert result["referral_cents"]==(245 if has_ref else 0)
    b=BytesIO();Image.new("RGBA",(512,512)).save(b,format="PNG")
    with pytest.raises(ValueError):normalize_drawing(b.getvalue())
    b=BytesIO();Image.new("RGBA",(512,512),"red").save(b,format="PNG")
    with pytest.raises(ValueError):fingerprints(b.getvalue())

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_creator_market_contest_and_ledger(monkeypatch):
    monkeypatch.setattr(main.settings,"bot_token",TOKEN)
    monkeypatch.setattr(main.settings,"telegram_webhook_secret","test-market-secret-12345678901234567890")
    monkeypatch.setattr(main.settings,"market_moderator_ids","9203")
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    monkeypatch.setattr(main.settings,"market_payments_enabled",False)
    sent=[]
    async def fake_tg(method,payload,timeout=5):
        sent.append((method,payload))
        return "https://t.me/$testmarket" if method=="createInvoiceLink" else True
    monkeypatch.setattr(main,"tg_call",fake_tg)
    with TestClient(main.app) as c:
        def auth(uid,ref=None):
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid,extra={"start_param":f"ref_{ref}"} if ref else None)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        author=auth(9201); ref=auth(9204); buyer=auth(9202,9204); admin=auth(9203)
        def get(path,h):
            r=c.get(path,headers=h);assert r.status_code==200,r.text;return r.json()
        def post(path,h,data=None):
            return c.post(path,headers=h,json=data or {})
        def upload(h,png,title="My original cat"):
            return c.post("/api/studio/drawing",params={"title":title},headers=h|{"Content-Type":"image/png"},content=png)
        assert c.post("/api/studio/drawing",content=art(),headers={"Content-Type":"image/png"}).status_code==401
        assert upload(author,b"not a png").status_code==400
        assert upload(author,b"x"*(1150*1024+1)).status_code==413
        q=get("/api/me",author)["user"]["free_quota_left"]
        first=upload(author,art())
        assert first.status_code==200,first.text
        aid=first.json()["asset"]["asset_id"]
        assert get("/api/me",author)["user"]["free_quota_left"]==q
        assert get("/api/assets",author)["assets"][0]["prompt"]=="My original cat"
        assert upload(author,art()).json()["asset"]["asset_id"]==aid
        assert len(get("/api/assets",author)["assets"])==1
        assert c.get(f"/api/assets/{aid}/image",headers=buyer).status_code==404
        assert c.get(f"/api/assets/{aid}/image",headers=author).content==normalize_drawing(art())[0]
        params={"asset_id":aid,"title":"Космический кот","category":"animals","rights_confirmed":True}
        assert post("/api/creator/draft",buyer,params).status_code==404
        assert post("/api/creator/draft",author,params|{"rights_confirmed":False}).status_code==400
        draft=post("/api/creator/draft",author,params)
        assert draft.status_code==200,draft.text
        sid=draft.json()["submission_id"]
        assert get("/api/creator/status",author)["submissions"][0]["status"]=="pending"
        assert c.get(f"/api/market/{sid}/image",headers=buyer).status_code==404
        assert c.get(f"/api/market/{sid}/image",headers=admin).status_code==200
        assert c.get("/api/moderation",headers=buyer).status_code==403
        assert get("/api/market?category=animals",buyer)["items"]==[]
        item=next(x for x in get("/api/moderation",admin)["items"] if x["submission_id"]==sid)
        assert item["can_approve"] and item["can_reject"] and not item["mine"]
        monkeypatch.setattr(main.settings,"market_moderator_ids","9203,9201")
        own=next(x for x in get("/api/moderation",author)["items"] if x["submission_id"]==sid)
        assert own["mine"] and not own["can_approve"] and not own["can_reject"]
        assert post(f"/api/moderation/{sid}/review",author,{"approve":True}).status_code==409
        monkeypatch.setattr(main.settings,"market_moderator_ids","9203")
        assert post(f"/api/moderation/{sid}/review",author,{"approve":True}).status_code==403
        # Identical pixels of another user's PNG cannot enter moderation.
        copied=upload(buyer,art()).json()["asset"]["asset_id"]
        assert post("/api/creator/draft",buyer,params|{"asset_id":copied}).status_code==409
        assert post(f"/api/moderation/{sid}/review",admin,{"approve":True}).status_code==200
        assert get("/api/market?q=КОТ&category=animals",buyer)["items"][0]["submission_id"]==sid
        assert get("/api/market?q=dog",buyer)["items"]==[]
        assert get("/api/market?scope=mine",buyer)["items"]==[]
        assert get("/api/market?scope=mine",author)["items"][0]["submission_id"]==sid
        assert get("/api/market?scope=purchased",buyer)["items"]==[]
        assert not get("/api/market?offset=24",buyer)["has_more"]
        assert c.get("/api/market?scope=invalid",headers=buyer).status_code==400
        assert c.get(f"/api/market/{sid}/image",headers=buyer).content==normalize_drawing(art())[1]
        assert c.get(f"/api/market/{sid}/purchased",headers=buyer).status_code==404
        assert post(f"/api/creator/{sid}/publish",author).status_code==503
        assert post("/api/billing/create-invoice",author,{"product_code":"creator_pass_7d"}).status_code==503
        assert post("/api/contests/enter",buyer,{"submission_id":sid}).status_code==403
        entry=post("/api/contests/enter",author,{"submission_id":sid})
        assert entry.status_code==200,entry.text
        eid=entry.json()["entry_id"]
        assert post("/api/contests/enter",author,{"submission_id":sid}).status_code==409
        assert post("/api/contests/vote",author,{"entry_id":eid}).status_code==400
        with ThreadPoolExecutor(max_workers=2) as pool:
            votes=list(pool.map(lambda _:post("/api/contests/vote",buyer,{"entry_id":eid}),range(2)))
        assert sorted(x.status_code for x in votes)==[200,409]
        assert get("/api/contests",buyer)["items"][0]["votes"]==1
        quiz=get("/api/games/quiz",buyer)
        assert "answer" not in quiz
        from datetime import date
        answer=QUIZ[date.fromisoformat(quiz["day"]).toordinal()%len(QUIZ)][2]
        assert post("/api/games/quiz",buyer,{"day":quiz["day"],"answer":answer}).json()["correct"]
        assert post("/api/games/quiz",buyer,{"day":quiz["day"],"answer":answer}).status_code==409
        assert get("/api/games/quiz",buyer)["score"]==1
        # All payment calls beyond this point are synthetic; no money or real API.
        monkeypatch.setattr(main.settings,"payments_enabled",True)
        monkeypatch.setattr(main.settings,"image_generation_enabled",True)
        monkeypatch.setattr(main.settings,"cloudflare_account_id","0"*32)
        monkeypatch.setattr(main.settings,"cloudflare_api_token","test")
        assert post("/api/billing/create-invoice",author,{"product_code":"creator_pass_7d"}).status_code==503
        monkeypatch.setattr(main.settings,"market_payments_enabled",True)
        assert get("/api/market?category=animals",buyer)["items"]==[]
        assert c.get(f"/api/market/{sid}/image",headers=buyer).status_code==404
        assert c.get(f"/api/contests/{eid}/image",headers=buyer).status_code==200
        wh={"X-Telegram-Bot-Api-Secret-Token":main.settings.telegram_webhook_secret}
        def pay(h,uid,code,amount,charge,base,listing_id=None):
            payload={"product_code":code}
            if listing_id:payload.update({"listing_id":listing_id,"expected_price_xtr":amount})
            inv=post("/api/billing/create-invoice",h,payload)
            assert inv.status_code==200,inv.text
            oid=inv.json()["order_id"]
            query={"id":charge,"from":{"id":uid},"currency":"XTR","total_amount":amount,"invoice_payload":oid}
            assert post("/api/tg/webhook",wh,{"update_id":base,"pre_checkout_query":query}).status_code==200
            assert sent[-1][1]["ok"]
            sp={"currency":"XTR","total_amount":amount,"invoice_payload":oid,"telegram_payment_charge_id":charge}
            event={"update_id":base+1,"message":{"from":{"id":uid},"successful_payment":sp}}
            assert post("/api/tg/webhook",wh,event).status_code==200
            assert post("/api/tg/webhook",wh,event|{"update_id":base+2}).status_code==200
            return sp
        pp=pay(author,9201,"creator_pass_7d",99,"creator-test-pass",92001)
        assert get("/api/creator/status",author)["active"]
        assert post(f"/api/creator/{sid}/publish",author).status_code==200
        assert post("/api/billing/create-invoice",author,{"product_code":"market_sticker_49","listing_id":sid}).status_code==404
        # Simulate expiry without refund. Previously published goods remain purchasable.
        async def expire():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE orders SET paid_at=now()-interval '8 days' WHERE order_id=$1",UUID(pp["invoice_payload"]))
        c.portal.call(expire)
        assert not get("/api/creator/status",author)["active"]
        assert get("/api/market?category=animals",buyer)["items"][0]["submission_id"]==sid
        sp=pay(buyer,9202,"market_sticker_49",49,"creator-test-sale",92011,sid)
        assert c.get(f"/api/market/{sid}/purchased",headers=buyer).content==normalize_drawing(art())[0]
        assert c.get(f"/api/market/{sid}/purchased",headers=ref).status_code==404
        d=get("/api/creator/status",author)
        assert d["sales"]==1 and d["earned_cents"]==1225 and d["held_cents"]==1225 and len(d["ledger"])==1
        assert get("/api/creator/status",ref)["referral_cents"]==245
        assert post("/api/billing/create-invoice",buyer,{"product_code":"market_sticker_49","listing_id":sid,"expected_price_xtr":49}).status_code==409
        assert post("/api/tg/webhook",wh,{"update_id":92020,"message":{"refunded_payment":sp}}).status_code==200
        assert c.get(f"/api/market/{sid}/purchased",headers=buyer).status_code==404
        d=get("/api/creator/status",author)
        assert d["sales"]==0 and d["earned_cents"]==0 and d["ledger"][0]["status"]=="refunded"
        assert get("/api/creator/status",ref)["referral_cents"]==0
        assert post(f"/api/moderation/{sid}/review",admin,{"approve":False,"reason":"Policy violation"}).status_code==200
        assert get("/api/market?category=animals",buyer)["items"]==[]
        assert get("/api/contests",buyer)["items"]==[]

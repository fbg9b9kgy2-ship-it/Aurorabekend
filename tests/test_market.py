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
    assert fingerprints(clean)==(digest,"32d4b2b2c4c07012")
    for has_ref in (True,False):
        result=split_sale(49,has_ref)
        assert sum(result.values())==4900 and result["author_cents"]==2940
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
        import hashlib
        key=first.json()["asset"]["work_key"]
        assert key=="AURA-"+aid.upper()
        path="/api/works/verify/"+key
        assert c.get(path).status_code==401
        assert c.get(path,headers=buyer).status_code==404
        cert=get(path,author)
        assert cert["mine"] and cert["license"] is None
        assert cert["original_sha256"]==hashlib.sha256(normalize_drawing(art())[0]).hexdigest()
        assert "telegram_id" not in cert and "owner_id" not in cert
        assert get("/api/assets",author)["assets"][0]["work_key"]==key
        assert c.get(f"/api/assets/{aid}/image?thumbnail=true",headers=buyer).status_code==404
        thumb=c.get(f"/api/assets/{aid}/image?thumbnail=true",headers=author)
        assert thumb.status_code==200 and Image.open(BytesIO(thumb.content)).size==(128,128)
        assert "no-store" in thumb.headers["cache-control"]
        async def immutable():
            async with main.db.acquire() as conn:
                with pytest.raises(Exception,match="Registered artwork identity is immutable"):
                    await conn.execute("UPDATE assets SET owner_id=9202 WHERE asset_id=$1",UUID(aid))
        c.portal.call(immutable)
        assert get("/api/me",author)["user"]["free_quota_left"]==q
        assert get("/api/assets",author)["assets"][0]["prompt"]=="My original cat"
        assert upload(author,art()).json()["asset"]["asset_id"]==aid
        assert len(get("/api/assets",author)["assets"])==1
        # Keep deduplication even if the per-account storage ceiling is reached.
        from app import market
        with monkeypatch.context() as limited:
            limited.setattr(market,"DRAWING_USER_BYTES_CAP",1)
            r=upload(author,art("#f0a345","square"))
            assert r.status_code==429 and r.json()["detail"]=="Drawing personal storage limit reached"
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
        async def mod_frozen(value):
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE users SET is_frozen=$1 WHERE telegram_id=9203",value)
        c.portal.call(mod_frozen,True)
        try:
            assert c.get(f"/api/market/{sid}/image",headers=admin).status_code==404
        finally:
            c.portal.call(mod_frozen,False)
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
        assert get("/api/market?q="+key,buyer)["items"]==[]
        assert c.get(path,headers=buyer).status_code==404
        assert c.get(f"/api/market/{sid}/image",headers=buyer).status_code==404
        assert c.get(f"/api/market?similar={sid}",headers=buyer).status_code==404
        assert post("/api/contests/enter",author,{"submission_id":sid}).status_code==403
        assert get(path,author)["mine"]
        assert c.get(f"/api/market/{sid}/image",headers=admin).status_code==200
        assert get("/api/creator/status",author)["free_publications_left"]==3
        assert post(f"/api/creator/{sid}/publish",buyer).status_code==409
        pub=post(f"/api/creator/{sid}/publish",author)
        assert pub.status_code==200 and pub.json()["publication_kind"]=="free" and not pub.json()["payments_enabled"]
        assert post(f"/api/creator/{sid}/publish",author).status_code==409
        assert get("/api/creator/status",author)["free_publications_left"]==2
        # Similar pixels are a case for an independent human, not proof of theft.
        near=upload(buyer,art("#bd4adf"),"BOT near copy").json()["asset"]["asset_id"]
        pending=post("/api/creator/draft",buyer,params|{"asset_id":near,"title":"BOT similar"})
        assert pending.status_code==200,pending.text
        near_sid=pending.json()["submission_id"]
        assert pending.json()["technical_status"]=="review"
        candidate=next(x for x in get("/api/moderation",admin)["items"] if x["submission_id"]==near_sid)
        assert candidate["technical_status"]=="review" and "similar_work" in candidate["technical_reasons"]
        assert any(str(x["submission_id"])==sid and x["work_key"]==key for x in candidate["matches"])
        assert post(f"/api/moderation/{near_sid}/review",admin,{"approve":True}).status_code==400
        async def freeze_creator(frozen):
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE users SET is_frozen=$1 WHERE telegram_id=9202",frozen)
        c.portal.call(freeze_creator,True)
        blocked=next(x for x in get("/api/moderation",admin)["items"] if x["submission_id"]==near_sid)
        assert blocked["technical_status"]=="blocked" and not blocked["can_approve"]
        assert post(f"/api/moderation/{near_sid}/review",admin,{"approve":True,"reason":"BOT reviewed"}).status_code==409
        c.portal.call(freeze_creator,False)
        assert post(f"/api/moderation/{near_sid}/review",admin,{"approve":False,"reason":"BOT requires independent review"}).status_code==200
        async def audit_rows():
            async with main.db.acquire() as conn:
                rows=await conn.fetch("SELECT action,technical_status FROM artwork_moderation_audit WHERE submission_id=$1 ORDER BY id",UUID(near_sid))
                assert [r["action"] for r in rows]==["registry_check","reject"]
                assert await conn.fetchval("SELECT NOT has_table_privilege(current_user,'artwork_moderation_audit','DELETE')")
        c.portal.call(audit_rows)
        assert get("/api/market?q=КОТ&category=animals",buyer)["items"][0]["submission_id"]==sid
        assert get("/api/market?q=dog",buyer)["items"]==[]
        assert get("/api/market?q="+key,buyer)["items"][0]["work_key"]==key
        cert=get(path,buyer)
        assert not cert["mine"] and cert["license"] is None and cert["moderation_status"]=="approved"
        assert get("/api/market?scope=mine",buyer)["items"]==[]
        assert get("/api/market?scope=mine",author)["items"][0]["submission_id"]==sid
        assert get("/api/market?scope=purchased",buyer)["items"]==[]
        assert not get("/api/market?offset=24",buyer)["has_more"]
        assert c.get("/api/market?scope=invalid",headers=buyer).status_code==400
        assert c.get(f"/api/market/{sid}/image",headers=buyer).content==normalize_drawing(art())[1]
        assert c.get(f"/api/market/{sid}/purchased",headers=buyer).status_code==404
        async def more_approved():
            # Additional approved fixtures; existing test above covers genuine moderation.
            async with main.db.acquire() as conn,conn.transaction():
                ids=[]
                for i in range(3):
                    a=await conn.fetchval("""INSERT INTO assets(owner_id,preset_code,prompt,preview_png,clean_png)
                        VALUES(9201,'manual_drawing',$1,$2,$2) RETURNING asset_id""","Free-slot fixture "+str(i),art("#245cab","triangle"))
                    ids.append(str(await conn.fetchval("""INSERT INTO creator_submissions(owner_id,asset_id,title,category,pixel_hash,perceptual_hash,status)
                        VALUES(9201,$1,$2,'other',$3,'0000000000000000','approved') RETURNING submission_id""",a,"Free slot fixture "+str(i),"free-slot-fixture-"+str(i))))
                return ids
        more=c.portal.call(more_approved)
        for extra in more[:2]:
            assert post(f"/api/creator/{extra}/publish",author).json()["publication_kind"]=="free"
        assert post(f"/api/creator/{more[2]}/publish",author).status_code==403
        assert get("/api/creator/status",author)["free_publications_left"]==0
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
        # Existing votes stay stored (one vote per account), but restricted voters
        # cannot influence the public leaderboard until restrictions are lifted.
        async def voter_state(frozen,mode):
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE users SET is_frozen=$1 WHERE telegram_id=9202",frozen)
                await conn.execute("""INSERT INTO account_restrictions(user_id,mode,reason,changed_by)
                    VALUES(9202,$1,'QA restriction',9203) ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode""",mode)
        for frozen,mode in ((True,"none"),(False,"partial"),(False,"full")):
            c.portal.call(voter_state,frozen,mode)
            assert get("/api/contests",author)["items"][0]["votes"]==0
        c.portal.call(voter_state,False,"none")
        assert get("/api/contests",author)["items"][0]["votes"]==1
        assert post("/api/contests/vote",buyer,{"entry_id":eid}).status_code==409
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
        assert get("/api/market?category=animals",buyer)["items"][0]["submission_id"]==sid
        assert c.get(f"/api/market/{sid}/image",headers=buyer).status_code==200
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
        pp=pay(author,9201,"creator_pass_7d",49,"creator-test-pass",92001)
        assert get("/api/creator/status",author)["active"]
        assert post(f"/api/creator/{more[2]}/publish",author).json()["publication_kind"]=="pass"
        assert get("/api/creator/status",author)["published_this_pass"]==1
        assert post("/api/billing/create-invoice",author,{"product_code":"market_sticker_49","listing_id":sid}).status_code==404
        # Simulate expiry without refund. Previously published goods remain purchasable.
        async def expire():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE orders SET paid_at=now()-interval '8 days' WHERE order_id=$1",UUID(pp["invoice_payload"]))
        c.portal.call(expire)
        assert not get("/api/creator/status",author)["active"]
        assert any(x["submission_id"]==more[2] and x["published_at"] for x in get("/api/creator/status",author)["submissions"])
        assert get("/api/market?category=animals",buyer)["items"][0]["submission_id"]==sid
        sp=pay(buyer,9202,"market_sticker_49",29,"creator-test-sale",92011,sid)
        license_path="/api/works/verify/AURA-L-"+sp["invoice_payload"].upper()
        bought=get(path,buyer)["license"]
        assert bought["status"]=="active" and bought["kind"]=="personal_use"
        assert get(license_path,buyer)["license"]==bought
        assert get(license_path,author)["license"]==bought
        # Restriction prevents delivery, but is not a payment refund/revocation.
        c.portal.call(voter_state,False,"full")
        try:
            assert get(license_path,author)["license"]["status"]=="unavailable"
            assert c.get(license_path,headers=buyer).status_code==403
            assert c.get(f"/api/market/{sid}/purchased",headers=buyer).status_code==403
        finally:
            c.portal.call(voter_state,False,"none")
        assert get(license_path,author)["license"]==bought
        assert c.get(license_path,headers=ref).status_code==404
        assert get(path,author)["license"] is None
        assert c.get(f"/api/market/{sid}/purchased",headers=buyer).content==normalize_drawing(art())[0]
        assert c.get(f"/api/market/{sid}/purchased",headers=ref).status_code==404
        d=get("/api/creator/status",author)
        assert d["sales"]==1 and d["earned_cents"]==1740 and d["held_cents"]==1740 and len(d["ledger"])==1
        assert get("/api/creator/status",ref)["referral_cents"]==145
        assert post("/api/billing/create-invoice",buyer,{"product_code":"market_sticker_49","listing_id":sid,"expected_price_xtr":29}).status_code==409
        assert post("/api/tg/webhook",wh,{"update_id":92020,"message":{"refunded_payment":sp}}).status_code==200
        assert get(license_path,buyer)["license"]["status"]=="refunded"
        assert get(license_path,author)["license"]["status"]=="refunded"
        assert c.get(f"/api/market/{sid}/purchased",headers=buyer).status_code==404
        d=get("/api/creator/status",author)
        assert d["sales"]==0 and d["earned_cents"]==0 and d["ledger"][0]["status"]=="refunded"
        assert get("/api/creator/status",ref)["referral_cents"]==0
        assert post(f"/api/moderation/{sid}/review",admin,{"approve":False,"reason":"Policy violation"}).status_code==200
        assert get("/api/market?category=animals",buyer)["items"]==[]
        assert get("/api/contests",buyer)["items"]==[]

        # Pass refund revokes only pass-funded publication, not free works or existing sales.
        assert post("/api/tg/webhook",wh,{"update_id":92021,"message":{"refunded_payment":pp}}).status_code==200
        st=get("/api/creator/status",author)
        assert not next(x for x in st["submissions"] if x["submission_id"]==more[2])["published_at"]
        assert all(next(x for x in st["submissions"] if x["submission_id"]==extra)["published_at"] for extra in more[:2])
        for extra in more:
            assert post(f"/api/moderation/{extra}/review",admin,{"approve":False,"reason":"End of fixture"}).status_code==200

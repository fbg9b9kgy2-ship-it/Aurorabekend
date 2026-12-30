"""Requires a fresh Postgres DB with migrated schema + Redis; no real Stars."""
import asyncio
import os
import json
from uuid import UUID
from io import BytesIO
import pytest
from PIL import Image
from fastapi.testclient import TestClient
from app import main
from app.images import prepare_sticker
from tests.test_security import signed_init,TOKEN

pytestmark=pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"), reason="Requires fresh integration services")
def test_payment_and_refund(monkeypatch):
    settings=main.settings
    monkeypatch.setattr(settings,"bot_token",TOKEN)
    monkeypatch.setattr(settings,"telegram_webhook_secret","test-secret-123456789012345678901234567890")
    monkeypatch.setattr(settings,"image_generation_enabled",True)
    monkeypatch.setattr(settings,"openai_api_key","fake-test-key")
    monkeypatch.setattr(settings,"image_model","test-model")
    monkeypatch.setattr(settings,"payments_enabled",True)
    b=BytesIO()
    Image.new("RGBA",(32,32),(0,255,0,255)).save(b,format="PNG")
    pngs=prepare_sticker(b.getvalue())
    calls=[]
    async def fake_tg(method,payload,timeout=5):
        calls.append((method,payload))
        return "https://t.me/$fake" if method=="createInvoiceLink" else True
    async def generate(*args):
        return pngs
    monkeypatch.setattr(main,"tg_call",fake_tg)
    monkeypatch.setattr(main,"generate_image",generate)
    wh={"X-Telegram-Bot-Api-Secret-Token":settings.telegram_webhook_secret}
    with TestClient(main.app) as c:
        raw=signed_init()
        session=c.post("/api/auth/session",json={"init_data":raw})
        assert session.status_code==200,session.text
        assert c.post("/api/auth/session",json={"init_data":raw}).status_code==409
        auth={"Authorization":"Bearer "+session.json()["access_token"]}
        gen=c.post("/api/studio/generate",json={"prompt":"cat"},headers=auth)
        assert gen.status_code==200,gen.text
        aid=gen.json()["asset"]["asset_id"]
        url=f"/api/assets/{aid}/image"
        assert c.get(url,headers=auth).content==pngs[1]
        assert c.get(url).status_code==401
        other=c.post("/api/auth/session",json={"init_data":signed_init(uid=456)}).json()
        assert c.get(url,headers={"Authorization":"Bearer "+other["access_token"]}).status_code==404
        assert c.post("/api/studio/generate",json={"prompt":"cat"},headers=auth).status_code==403
        assert c.post("/api/billing/create-invoice",json={"product_code":"raid_boost"},headers=auth).status_code==400
        inv=c.post("/api/billing/create-invoice",json={"product_code":"remove_watermark_35","asset_id":aid},headers=auth)
        assert inv.status_code==200,inv.text
        oid=inv.json()["order_id"]
        assert calls[-1][1]["currency"]=="XTR"
        assert calls[-1][1]["prices"][0]["amount"]==35
        q={"id":"q1","from":{"id":123},"currency":"XTR","total_amount":35,"invoice_payload":oid}
        assert c.post("/api/tg/webhook",json={"update_id":1,"pre_checkout_query":q},headers=wh).status_code==200
        assert calls[-1][1]["ok"] is True
        assert c.get(url,headers=auth).content==pngs[1]
        q["id"]="q2"
        c.post("/api/tg/webhook",json={"update_id":2,"pre_checkout_query":q},headers=wh)
        assert calls[-1][1]["ok"] is False
        payment={"currency":"XTR","total_amount":35,"invoice_payload":oid,"telegram_payment_charge_id":"test-charge"}
        event={"update_id":3,"message":{"from":{"id":123},"successful_payment":payment}}
        assert c.post("/api/tg/webhook",json=event).status_code==403
        assert c.post("/api/tg/webhook",json=event,headers=wh).status_code==200
        assert c.post("/api/tg/webhook",json=event,headers=wh).status_code==200
        assert c.get(url,headers=auth).content==pngs[0]
        assert c.get("/api/orders/"+oid,headers=auth).json()["status"]=="paid"
        refund={"update_id":4,"message":{"refunded_payment":payment}}
        assert c.post("/api/tg/webhook",json=refund,headers=wh).status_code==200
        assert c.post("/api/tg/webhook",json=refund,headers=wh).status_code==200
        assert c.get(url,headers=auth).content==pngs[1]
        assert c.get("/api/orders/"+oid,headers=auth).json()["status"]=="refunded"
        inv=c.post("/api/billing/create-invoice",json={"product_code":"bundle_5_hd"},headers=auth)
        assert inv.status_code==200,inv.text
        boid=inv.json()["order_id"]
        q={"id":"bundle","from":{"id":123},"currency":"XTR","total_amount":149,"invoice_payload":boid}
        c.post("/api/tg/webhook",json={"update_id":5,"pre_checkout_query":q},headers=wh)
        assert calls[-1][1]["ok"] is True
        bp={"currency":"XTR","total_amount":149,"invoice_payload":boid,"telegram_payment_charge_id":"bundle-charge"}
        be={"update_id":6,"message":{"from":{"id":123},"successful_payment":bp}}
        assert c.post("/api/tg/webhook",json=be,headers=wh).status_code==200
        # Same charge with new update ID still must not duplicate credits.
        assert c.post("/api/tg/webhook",json=be|{"update_id":7},headers=wh).status_code==200
        assert c.get("/api/me",headers=auth).json()["user"]["clean_credits"]==5
        assert c.post("/api/assets/"+aid+"/unlock",headers=auth).status_code==200
        assert c.get("/api/me",headers=auth).json()["user"]["clean_credits"]==4
        assert c.get(url,headers=auth).content==pngs[0]
        bre={"update_id":8,"message":{"refunded_payment":bp}}
        assert c.post("/api/tg/webhook",json=bre,headers=wh).status_code==200
        user=c.get("/api/me",headers=auth).json()["user"]
        assert user["clean_credits"]==0 and user["is_frozen"] and user["debt_credits"]==1
        assert c.get(url,headers=auth).content==pngs[1]

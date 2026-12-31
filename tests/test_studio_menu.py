import asyncio
from app import main

def test_staging_menu_checks_bot_identity_and_readback(monkeypatch):
    for k,v in {"railway_environment_name":"staging","public_base_url":main.STAGING_BASE,"payments_enabled":False,"bot_token":"test-only"}.items():
        monkeypatch.setattr(main.settings,k,v)
    calls=[]
    username="AuraIA27bot"
    current={"type":"web_app","text":"AURA","web_app":{"url":"https://old.example"}}
    async def tg(method,data):
        nonlocal current
        calls.append(method)
        if method=="getMe":
            return {"username":username}
        if method=="getChatMenuButton":
            return current
        if method=="setChatMenuButton":
            current=data["menu_button"]|{"future_field":True}
            return True
        raise AssertionError("Unexpected Telegram call")
    monkeypatch.setattr(main,"tg_call",tg)
    asyncio.run(main.sync_staging_bot_menu())
    assert calls==["getMe"]
    calls.clear()
    username="AuraIA261bot"
    asyncio.run(main.sync_staging_bot_menu())
    assert calls==["getMe","getChatMenuButton","setChatMenuButton","getChatMenuButton"]
    assert current["web_app"]["url"]==main.STAGING_MENU_URL
    calls.clear()
    asyncio.run(main.sync_staging_bot_menu())
    assert calls==["getMe","getChatMenuButton","getChatMenuButton"]
    calls.clear()
    monkeypatch.setattr(main.settings,"railway_environment_name","production")
    asyncio.run(main.sync_staging_bot_menu())
    assert not calls
    monkeypatch.setattr(main.settings,"railway_environment_name","staging")
    monkeypatch.setattr(main.settings,"payments_enabled",True)
    asyncio.run(main.sync_staging_bot_menu())
    assert not calls

def test_engine_catalog_staging_only(monkeypatch):
    for k,v in {"public_base_url":main.STAGING_BASE,"image_generation_enabled":True,"cloudflare_account_id":"0"*32,"cloudflare_api_token":"fake","payments_enabled":False}.items():
        monkeypatch.setattr(main.settings,k,v)
    assert main.features()["image_engines"]==["flux_schnell","flux_klein"]
    monkeypatch.setattr(main.settings,"public_base_url","https://production.example")
    assert main.features()["image_engines"]==["flux_schnell"]

def test_engine_dispatch_is_allowlisted(monkeypatch):
    from fastapi import HTTPException
    import pytest
    for k,v in {"public_base_url":main.STAGING_BASE,"image_generation_enabled":True,"cloudflare_account_id":"0"*32,"cloudflare_api_token":"fake","payments_enabled":False}.items():
        monkeypatch.setattr(main.settings,k,v)
    calls=[]
    async def fast(*args):
        calls.append("fast")
        return "fast"
    async def klein(*args):
        calls.append("klein")
        return "klein"
    async def job(uid,path,preset,prompt,fn,*,use_paid):
        assert uid==123 and path=="/api/studio/generate" and not use_paid
        return await fn()
    monkeypatch.setattr(main,"generate_image",fast)
    monkeypatch.setattr(main,"generate_klein",klein)
    monkeypatch.setattr(main,"run_image_job",job)
    assert asyncio.run(main.generate(main.GenerateRequest(prompt="cat",engine="auto"),123))=="fast"
    assert asyncio.run(main.generate(main.GenerateRequest(prompt="cat",engine="flux_klein"),123))=="klein"
    assert calls==["fast","klein"]
    with pytest.raises(ValueError):
        main.GenerateRequest(prompt="cat",engine="https://example.com")
    monkeypatch.setattr(main.settings,"public_base_url","https://production.example")
    with pytest.raises(HTTPException) as e:
        asyncio.run(main.generate(main.GenerateRequest(prompt="cat",engine="flux_klein"),123))
    assert e.value.status_code==503 and calls==["fast","klein"]

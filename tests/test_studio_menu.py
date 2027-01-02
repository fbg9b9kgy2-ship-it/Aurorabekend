import asyncio
from app import main
from app.test_wallet import STAGING_ID

def test_staging_menu_checks_bot_identity_and_readback(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    for k,v in {"railway_environment_name":"staging","public_base_url":main.STAGING_BASE,"payments_enabled":False,"market_payments_enabled":False,"ai_sales_enabled":False,"bot_token":"test-only"}.items():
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
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","not-staging")
    asyncio.run(main.sync_staging_bot_menu())
    assert not calls
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    monkeypatch.setattr(main.settings,"payments_enabled",True)
    asyncio.run(main.sync_staging_bot_menu())
    assert not calls

def test_engine_catalog_staging_only(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    for k,v in {"public_base_url":main.STAGING_BASE,"image_generation_enabled":True,"cloudflare_account_id":"0"*32,"cloudflare_api_token":"fake","payments_enabled":False,"market_payments_enabled":False,"ai_sales_enabled":False}.items():
        monkeypatch.setattr(main.settings,k,v)
    assert main.features()["image_engines"]==["flux_schnell","flux_klein"]
    catalog={m["id"]:m for m in main.features()["image_catalog"]}
    assert catalog["auto"]["text"]=="available"
    assert catalog["flux_schnell"]["photo"]=="unsupported"
    for key in ("nano_banana","gpt_image","stable_diffusion"):
        assert catalog[key]["text"]==catalog[key]["photo"]=="not_connected"
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","other")
    assert main.features()["image_engines"]==["flux_schnell"]
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    monkeypatch.setattr(main.settings,"public_base_url","https://production.example")
    assert main.features()["image_engines"]==["flux_schnell"]

def test_engine_dispatch_is_allowlisted(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    from fastapi import HTTPException
    import pytest
    for k,v in {"public_base_url":main.STAGING_BASE,"image_generation_enabled":True,"cloudflare_account_id":"0"*32,"cloudflare_api_token":"fake","payments_enabled":False,"market_payments_enabled":False,"ai_sales_enabled":False}.items():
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
    assert asyncio.run(main.generate(main.GenerateRequest(prompt="cat",consent=True,engine="auto"),123))=="fast"
    assert asyncio.run(main.generate(main.GenerateRequest(prompt="cat",consent=True,engine="flux_klein"),123))=="klein"
    assert calls==["fast","klein"]
    for engine in ("https://example.com","nano_banana","gpt_image","stable_diffusion"):
        with pytest.raises(ValueError):
            main.GenerateRequest(prompt="cat",consent=True,engine=engine)
    monkeypatch.setattr(main.settings,"public_base_url","https://production.example")
    with pytest.raises(HTTPException) as e:
        asyncio.run(main.generate(main.GenerateRequest(prompt="cat",consent=True,engine="flux_klein"),123))
    assert e.value.status_code==503 and calls==["fast","klein"]


def test_staging_webhook_is_opt_in_and_never_redirects(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", STAGING_ID)
    for k,v in {"railway_environment_name":"staging","public_base_url":main.STAGING_BASE,
                "payments_enabled":False,"market_payments_enabled":False,"ai_sales_enabled":False,
                "rewarded_enabled":False,"closed_beta_enabled":True,"bot_token":"test-only",
                "telegram_webhook_secret":"s"*48,"staging_webhook_sync_enabled":False}.items():
        monkeypatch.setattr(main.settings,k,v)
    calls=[]
    username="AuraIA261bot"
    target=main.STAGING_BASE+"/api/tg/webhook"
    info={"url":""}
    async def fake(method,data):
        nonlocal info
        calls.append(method)
        if method=="getMe": return {"username":username}
        if method=="getWebhookInfo": return info
        if method=="setWebhook":
            assert data=={"url":target,"secret_token":"s"*48,
                          "allowed_updates":["message","pre_checkout_query"],"drop_pending_updates":False}
            info={"url":data["url"],"allowed_updates":data["allowed_updates"]}
            return True
        raise AssertionError("Unexpected Telegram call")
    monkeypatch.setattr(main,"tg_call",fake)
    asyncio.run(main.sync_staging_webhook())
    assert not calls
    monkeypatch.setattr(main.settings,"staging_webhook_sync_enabled",True)
    username="AuraIA27bot"
    asyncio.run(main.sync_staging_webhook())
    assert calls==["getMe"]
    calls.clear()
    username="AuraIA261bot"
    info={"url":"https://elsewhere.example/webhook"}
    asyncio.run(main.sync_staging_webhook())
    assert calls==["getMe","getWebhookInfo"]
    calls.clear()
    info={"url":""}
    asyncio.run(main.sync_staging_webhook())
    assert calls==["getMe","getWebhookInfo","setWebhook","getWebhookInfo"]
    calls.clear()
    asyncio.run(main.sync_staging_webhook())
    assert calls==["getMe","getWebhookInfo","setWebhook","getWebhookInfo"]
    calls.clear()
    for k,bad in (("telegram_webhook_secret","short"),("railway_environment_name","production"),
                  ("public_base_url","https://elsewhere.example"),("closed_beta_enabled",False),
                  ("rewarded_enabled",True),("payments_enabled",True)):
        with monkeypatch.context() as patch:
            patch.setattr(main.settings,k,bad)
            asyncio.run(main.sync_staging_webhook())
            assert not calls
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","other")
    asyncio.run(main.sync_staging_webhook())
    assert not calls


def test_production_bot_connection_never_takes_over_without_permission(monkeypatch):
    import pytest
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",main.PRODUCTION_ID)
    for k,v in {"railway_environment_name":"production","public_base_url":main.PRODUCTION_BASE,
                "bot_token":"test-only","telegram_webhook_secret":"s"*48,
                "production_bot_sync_enabled":True,"production_migrate_legacy":False}.items():
        monkeypatch.setattr(main.settings,k,v)
    calls=[]
    username="AuraIA261bot"
    webhook={"url":"https://aurorabekend.onrender.com/api/tg/webhook"}
    menu={"type":"web_app","web_app":{"url":"https://fbg9b9kgy2-ship-it.github.io/Aurafrontend/"}}
    async def tg(method,data):
        nonlocal webhook,menu
        calls.append(method)
        if method=="getMe": return {"username":username}
        if method=="getWebhookInfo": return webhook
        if method=="getChatMenuButton": return menu
        if method=="setWebhook":
            assert data["url"]==main.PRODUCTION_BASE+"/api/tg/webhook"
            assert data["secret_token"]=="s"*48 and data["drop_pending_updates"] is False
            webhook={"url":data["url"],"allowed_updates":data["allowed_updates"]}
            return True
        if method=="setChatMenuButton": menu=data["menu_button"];return True
        raise AssertionError("Unexpected Telegram call")
    monkeypatch.setattr(main,"tg_call",tg)
    with pytest.raises(RuntimeError,match="Unexpected identity"):
        asyncio.run(main.verify_production_bot_identity())
    calls.clear()
    asyncio.run(main.sync_production_bot())
    assert calls==["getMe"]
    calls.clear()
    username="AuraIA27bot"
    asyncio.run(main.verify_production_bot_identity())
    assert calls==["getMe"]
    calls.clear()
    asyncio.run(main.sync_production_bot())
    assert calls==["getMe","getWebhookInfo","getChatMenuButton"]
    calls.clear()
    monkeypatch.setattr(main.settings,"production_migrate_legacy",True)
    webhook={"url":"https://foreign.example/webhook"}
    asyncio.run(main.sync_production_bot())
    assert calls==["getMe","getWebhookInfo","getChatMenuButton"]
    calls.clear()
    webhook={"url":"https://aurorabekend.onrender.com/api/tg/webhook"}
    asyncio.run(main.sync_production_bot())
    assert calls==["getMe","getWebhookInfo","getChatMenuButton","setWebhook","getWebhookInfo","setChatMenuButton","getChatMenuButton"]
    calls.clear()
    assert main.active_menu_url()==main.PRODUCTION_MENU_URL
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",main.STAGING_ID)
    asyncio.run(main.sync_production_bot())
    assert not calls
    monkeypatch.setattr(main.settings,"public_base_url",main.STAGING_BASE)
    assert main.active_menu_url()==main.STAGING_MENU_URL

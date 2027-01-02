import hashlib
import hmac
import json
import time
from urllib.parse import urlencode
import pytest
from fastapi import HTTPException
from app.security import verify_init_data,verify_ads_s2s_signature
from app.images import prepare_sticker
from PIL import Image, ImageChops
from io import BytesIO

TOKEN="test-bot-token"
def signed_init(uid=123,stamp=None,extra=None):
    fields={"auth_date":str(stamp if stamp is not None else int(time.time())),
            "user":json.dumps({"id":uid,"username":"tester"},separators=(",",":"))}
    fields.update(extra or {})
    data="\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    key=hmac.new(b"WebAppData",TOKEN.encode(),hashlib.sha256).digest()
    fields["hash"]=hmac.new(key,data.encode(),hashlib.sha256).hexdigest()
    return urlencode(fields)

def test_valid_init():
    assert verify_init_data(signed_init(),TOKEN)["user"]["id"]==123

@pytest.mark.parametrize("raw",[
    signed_init(stamp=int(time.time())-500),
    signed_init(stamp=int(time.time())+100),
    signed_init()+"&user=bad",
    signed_init().replace("tester","tampered"),
    signed_init(uid="123"),
    "hash=x&auth_date=0",
])
def test_reject_bad_init(raw):
    with pytest.raises(HTTPException) as ex:
        verify_init_data(raw,TOKEN)
    assert ex.value.status_code==401

def test_ads_signature():
    raw=b'{"nonce":"abc"}'
    sig=hmac.new(b"secret",raw,hashlib.sha256).hexdigest()
    assert verify_ads_s2s_signature(raw,sig,"secret")
    assert not verify_ads_s2s_signature(raw+b"!",sig,"secret")
    assert not verify_ads_s2s_signature(raw,sig,"")

def test_watermark_is_baked_into_png():
    b=BytesIO()
    Image.new("RGBA",(100,100),(0,255,0,255)).save(b,format="PNG")
    clean,preview=prepare_sticker(b.getvalue())
    c=Image.open(BytesIO(clean))
    p=Image.open(BytesIO(preview))
    assert c.size==p.size==(512,512)
    assert c.getpixel((40,110))==p.getpixel((40,110))
    bbox=ImageChops.difference(c.convert("RGB"),p.convert("RGB")).getbbox()
    assert bbox and bbox[0]>300 and bbox[1]>430
    assert clean!=preview


def test_validation_does_not_echo_sensitive_input():
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app)
    marker = "sensitive-test-marker"
    r = client.post("/api/auth/session", json={"init_data": marker * 2000})
    assert r.status_code == 422
    assert marker not in r.text
    assert r.json() == {"detail": "Invalid request"}


def test_private_api_schema_and_preview_headers():
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app)
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
    r = client.get("/preview")
    assert r.status_code == 200
    assert "object-src 'none'" in r.headers["content-security-policy"]
    import base64,re
    script=re.findall(r"<script>(.*?)</script>",r.text,re.S)[0]
    expected="'sha256-"+base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()+"'"
    script_policy=r.headers["content-security-policy"].split("script-src ")[1].split(";")[0]
    assert expected in script_policy and "'unsafe-inline'" not in script_policy
    assert "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"


def test_extended_prompt_validation():
    from app.main import GenerateRequest, EditRequest
    from pydantic import ValidationError
    text="a"*1000
    assert GenerateRequest(prompt=text,consent=True).prompt==text
    assert EditRequest(mode="custom",prompt=text,image_png="x",consent=True).prompt==text
    with pytest.raises(ValidationError): GenerateRequest(prompt=text+"a",consent=True)
    with pytest.raises(ValidationError): EditRequest(mode="custom",prompt=text+"a",image_png="x",consent=True)


def test_upload_rejects_uncredentialed_request_before_reading():
    """The ASGI guard responds before calling receive; no body allocation."""
    import asyncio
    from app.main import BoundPostBody
    async def main():
        sent=[]
        async def forbidden(*args):
            raise AssertionError("Body must not be read or forwarded")
        async def send(message):
            sent.append(message)
        guard=BoundPostBody(forbidden)
        scope={"type":"http","method":"POST","path":"/api/studio/drawing","headers":[]}
        await guard(scope,forbidden,send)
        assert sent[0]["status"]==401
        assert guard.active_uploads==0
    asyncio.run(main())

def test_webhook_rejected_before_body(monkeypatch):
    import asyncio
    from app.main import BoundPostBody, settings
    monkeypatch.setattr(settings,"telegram_webhook_secret","test-only-secret")
    monkeypatch.setattr(settings,"rewarded_enabled",False)
    async def test():
        sent=[]
        async def forbidden(*args):
            raise AssertionError("Unauthorized body must not be read")
        async def send(message): sent.append(message)
        guard=BoundPostBody(forbidden)
        for path in ("/api/tg/webhook","/api/ads/s2s-callback"):
            await guard({"type":"http","method":"POST","path":path,"headers":[]},forbidden,send)
            assert sent[-2]["status"]==403
        assert guard.active_posts==0
    asyncio.run(test())


def test_post_queue_limit_and_release():
    import asyncio
    from app.main import BoundPostBody
    async def test():
        started=asyncio.Event()
        release=asyncio.Event()
        sent=[]
        async def app(scope,receive,send):
            await receive()
        async def stalled():
            started.set()
            await release.wait()
            return {"type":"http.request","body":b"{}","more_body":False}
        async def forbidden():
            raise AssertionError("Over-limit body must not be read")
        async def send(message): sent.append(message)
        guard=BoundPostBody(app)
        guard.active_public_posts=7
        scope={"type":"http","method":"POST","path":"/api/auth/session","headers":[]}
        task=asyncio.create_task(guard(scope,stalled,send))
        await started.wait()
        assert guard.active_public_posts==8
        await guard(scope,forbidden,send)
        assert sent[0]["status"]==503
        release.set()
        await task
        assert guard.active_public_posts==7
    asyncio.run(test())

def test_verified_webhook_reserved_lane(monkeypatch):
    import asyncio
    from app.main import BoundPostBody,settings
    monkeypatch.setattr(settings,"telegram_webhook_secret","test-only-lane-secret")
    async def run():
        seen=[]
        async def app(scope,receive,send):
            seen.append((await receive())["body"])
        async def receive(): return {"type":"http.request","body":b"{}","more_body":False}
        async def send(message): pass
        guard=BoundPostBody(app)
        guard.active_posts=48
        scope={"type":"http","method":"POST","path":"/api/tg/webhook",
               "headers":[(b"x-telegram-bot-api-secret-token",b"test-only-lane-secret")]}
        await guard(scope,receive,send)
        assert seen==[b"{}"] and guard.active_webhooks==0 and guard.active_posts==48
    asyncio.run(run())

def test_rejected_beta_cannot_spend_global_egress(monkeypatch):
    import asyncio
    from app import main
    from types import SimpleNamespace
    from contextlib import asynccontextmanager
    calls=[]
    async def get(key): return "123"
    @asynccontextmanager
    async def acquire(): yield object()
    async def rate(*args): calls.append(args[-1])
    async def denied(*args): raise HTTPException(403,"Closed beta invitation required")
    monkeypatch.setattr(main,"cache",SimpleNamespace(get=get))
    monkeypatch.setattr(main,"db",SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(main,"enforce_sliding_window",rate)
    monkeypatch.setattr(main,"enforce_beta",denied)
    async def run():
        request=SimpleNamespace(method="GET",url=SimpleNamespace(path="/api/assets/test/image"))
        with pytest.raises(HTTPException) as error:
            await main.get_user(request,"Bearer fake")
        assert error.value.status_code==403
        assert calls==["authenticated-api"]
    asyncio.run(run())


def test_ai_consent_must_be_explicit_boolean():
    from app.main import GenerateRequest, EditRequest, CharacterRequest
    from pydantic import ValidationError
    from uuid import uuid4
    for model,params in [(GenerateRequest,{"prompt":"test"}),(EditRequest,{"mode":"custom","image_png":"x"}),(CharacterRequest,{"pack_id":uuid4(),"emotion":"joy"})]:
        for value in [False,1,"true",None]:
            with pytest.raises(ValidationError):
                model(**params,consent=value)
        with pytest.raises(ValidationError):
            model(**params)
        assert model(**params,consent=True).consent is True

def test_image_format_whitelist():
    import io
    from PIL import Image
    from app.images import prepare_sticker
    out=io.BytesIO()
    Image.new("RGB",(20,20)).save(out,format="TIFF")
    with pytest.raises(Exception):
        prepare_sticker(out.getvalue())
    out=io.BytesIO()
    Image.new("RGB",(20,20)).save(out,format="PNG")
    assert prepare_sticker(out.getvalue())[0].startswith(b"\x89PNG")


@pytest.mark.parametrize("flag", ["payments_enabled", "market_payments_enabled",
                                 "ai_sales_enabled", "rewarded_enabled", "closed_beta_enabled"])
@pytest.mark.parametrize("environment_name", ["staging", "renamed"])
def test_staging_launch_fails_before_dependencies(monkeypatch, flag, environment_name):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", main.STAGING_ID)
    monkeypatch.setattr(main.settings, "railway_environment_name", environment_name)
    for key in ("payments_enabled", "market_payments_enabled", "ai_sales_enabled", "rewarded_enabled"):
        monkeypatch.setattr(main.settings, key, False)
    monkeypatch.setattr(main.settings, "closed_beta_enabled", True)
    monkeypatch.setattr(main.settings, flag, flag != "closed_beta_enabled")
    async def forbidden(*args, **kwargs):
        raise AssertionError("Must reject unsafe staging flags before opening connections")
    monkeypatch.setattr(main.asyncpg, "create_pool", forbidden)
    with pytest.raises(RuntimeError, match="(monetization|Closed beta)"):
        with TestClient(main.app):
            pytest.fail("Unsafe staging started")


def test_staging_launch_safe_and_unknown_environment(monkeypatch):
    from app import main
    for key in ("payments_enabled", "market_payments_enabled", "ai_sales_enabled", "rewarded_enabled"):
        monkeypatch.setattr(main.settings, key, False)
    monkeypatch.setattr(main.settings, "closed_beta_enabled", True)
    monkeypatch.setattr(main.settings, "railway_environment_name", "staging")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", main.STAGING_ID)
    main.validate_staging_launch_config()
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "other")
    with pytest.raises(RuntimeError, match="Unrecognized staging"):
        main.validate_staging_launch_config()
    monkeypatch.setattr(main.settings, "railway_environment_name", "production")
    monkeypatch.setattr(main.settings, "payments_enabled", True)
    main.validate_staging_launch_config()


def test_preview_environment_is_server_owned_and_csp_is_stable(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    client=TestClient(main.app)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",main.STAGING_ID)
    staging=client.get("/preview?environment=production")
    assert 'data-aura-environment="staging"' in staging.text
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",main.PRODUCTION_ID)
    production=client.get("/preview?environment=staging")
    assert 'data-aura-environment="production"' in production.text
    assert staging.headers["content-security-policy"]==production.headers["content-security-policy"]
    assert 'aura-api-staging-f1206148.up.railway.app' not in production.text
    assert "location.origin" in production.text
    assert production.headers["cache-control"]=="no-store"

def test_fake_session_rejected_before_body(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app import main
    async def get(key): return None
    monkeypatch.setattr(main, "cache", SimpleNamespace(get=get))
    async def run():
        async def forbidden(*args): raise AssertionError("Invalid session must not read body")
        sent=[]
        async def send(message): sent.append(message)
        guard=main.BoundPostBody(forbidden)
        await guard({"type":"http","method":"POST","path":"/api/studio/edit","headers":[(b"authorization",b"Bearer fake-session")]}, forbidden,send)
        assert sent[0]["status"] == 401
        assert guard.active_preflight == guard.active_posts == guard.active_uploads == 0
    asyncio.run(run())


def test_owner_only_pilot_configuration(monkeypatch):
    from app import main
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", main.PRODUCTION_ID)
    for k,v in {"payments_enabled":True,"payment_pilot_user_id":777,"aura_admin_ids":"777","railway_environment_name":"production","production_bot_sync_enabled":True,
                "market_payments_enabled":False,"ai_sales_enabled":False,"rewarded_enabled":False,"image_generation_enabled":False}.items():
        monkeypatch.setattr(main.settings,k,v)
    assert main.payment_pilot_configured()
    assert main.payment_eligible(777) and not main.payment_eligible(778)
    assert main.features(777)["payments"] and not main.features(778)["payments"]
    assert not main.features()["payments"]
    for k,v in [("aura_admin_ids","777,778"),("payment_pilot_user_id",0),("market_payments_enabled",True),("production_bot_sync_enabled",False)]:
        with monkeypatch.context() as p:
            p.setattr(main.settings,k,v)
            assert not main.payment_actor_allowed(777)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "wrong")
    assert not main.payment_actor_allowed(777)

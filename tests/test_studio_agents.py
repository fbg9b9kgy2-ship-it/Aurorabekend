import os
from uuid import uuid4
import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app import main, studio_agents as agents
from app.test_wallet import STAGING_ID
from tests.test_security import signed_init,TOKEN

def enable(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    for k,v in {"bot_token":TOKEN,"public_base_url":agents.STAGING_URL,
                "image_generation_enabled":True,"cloudflare_account_id":"0"*32,
                "cloudflare_api_token":"fake-only","payments_enabled":False,"market_payments_enabled":False,"ai_sales_enabled":False}.items():
        monkeypatch.setattr(main.settings,k,v)

def test_provider_contract(monkeypatch):
    import asyncio
    enable(monkeypatch)
    async def respond(request):
        import json
        assert request.url.path.endswith("/ai/run/"+agents.MODEL)
        assert request.headers["authorization"]=="Bearer fake-only"
        body=json.loads(request.content)
        assert body["max_tokens"]==256 and body["stream"] is False
        assert body["messages"][1]["content"]=="кот"
        assert "tools" not in body
        return httpx.Response(200,json={"success":True,"result":{"response":"Кот в космосе"}})
    original=httpx.AsyncClient
    monkeypatch.setattr(agents.httpx,"AsyncClient",lambda **kwargs:original(transport=httpx.MockTransport(respond),**kwargs))
    assert asyncio.run(agents.call_model("idea","кот"))=="Кот в космосе"
    monkeypatch.setattr(main.settings,"public_base_url","https://production.example")
    assert not agents.configured()
    monkeypatch.setattr(main.settings,"public_base_url",agents.STAGING_URL)
    monkeypatch.setattr(main.settings,"payments_enabled",True)
    assert not agents.configured()
    monkeypatch.setattr(main.settings,"payments_enabled",False)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","wrong")
    assert not agents.configured()

def test_provider_rejects_invalid_and_oversized_response(monkeypatch):
    import asyncio
    enable(monkeypatch)
    original=httpx.AsyncClient
    payloads=[
        httpx.Response(200,content=b"x"*65537),
        httpx.Response(200,json={"success":True,"result":{"response":"bad\u0000text"}}),
        httpx.Response(200,json={"success":True,"result":{"response":"text","tool_calls":[{}]}}),
    ]
    async def respond(request):
        return payloads.pop(0)
    monkeypatch.setattr(agents.httpx,"AsyncClient",lambda **kwargs:original(transport=httpx.MockTransport(respond),**kwargs))
    for _ in range(3):
        with pytest.raises(HTTPException) as e:
            asyncio.run(agents.call_model("idea","кот"))
        assert e.value.status_code==502

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires test Postgres/Redis")
def test_agent_limits_and_isolation(monkeypatch):
    enable(monkeypatch)
    monkeypatch.setattr(agents,"PERSONAL_LIMIT",2)
    monkeypatch.setattr(agents,"DAILY_LIMIT",3)
    monkeypatch.setattr(agents,"TOTAL_LIMIT",4)
    calls=[]
    async def provider(role,prompt):
        calls.append(role)
        if role=="art":
            raise HTTPException(502,"Studio agent unavailable; attempt counted")
        return "Кот в космосе"
    monkeypatch.setattr(agents,"call_model",provider)
    with TestClient(main.app) as c:
        url="/api/studio/agents"
        def auth(uid):
            res=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid)})
            assert res.status_code==200,res.text
            return {"Authorization":"Bearer "+res.json()["access_token"]}
        a,b=auth(682121),auth(682122)
        data={"agent":"idea","prompt":"кот","consent":True,"request_id":str(uuid4())}
        assert c.get(url).status_code==401
        assert c.post(url+"/run",json=data).status_code==401
        assert c.get(url,headers=a).json()["personal_left"]==2
        before=c.get("/api/me",headers=a).json()["user"]
        assert c.post(url+"/run",headers=a,json=data|{"consent":False}).status_code==422
        assert c.post(url+"/run",headers=a,json=data|{"model":"arbitrary"}).status_code==422
        assert c.post(url+"/run",headers=a,json=data|{"prompt":" "*3}).status_code==422
        assert c.post(url+"/run",headers=a,json=data|{"prompt":"x"*601}).status_code==422
        assert c.post(url+"/run",headers=a,json=data|{"prompt":"bad\u0000text"}).status_code==422
        assert c.post(url+"/run",headers=a,json=data|{"agent":"arbitrary"}).status_code==422
        res=c.post(url+"/run",headers=a,json=data)
        assert res.status_code==200,res.text
        assert res.json()["output"]=="Кот в космосе" and res.json()["personal_left"]==1
        assert c.post(url+"/run",headers=a,json=data).status_code==409
        assert c.post(url+"/run",headers=a,json=data|{"agent":"art","request_id":str(uuid4())}).status_code==502
        assert c.get(url,headers=a).json()["personal_left"]==0
        assert c.post(url+"/run",headers=a,json=data|{"request_id":str(uuid4())}).status_code==429
        assert c.post(url+"/run",headers=b,json=data|{"request_id":str(uuid4())}).status_code==200
        assert c.post(url+"/run",headers=b,json=data|{"request_id":str(uuid4())}).status_code==429
        assert calls==["idea","art","idea"]
        after=c.get("/api/me",headers=a).json()["user"]
        for key in ("free_quota_left","photo_quota_left","clean_credits","ai_credits_left"):
            assert before[key]==after[key]
        monkeypatch.setattr(agents,"DAILY_LIMIT",10)
        monkeypatch.setattr(agents,"TOTAL_LIMIT",3)
        assert c.post(url+"/run",headers=b,json=data|{"request_id":str(uuid4())}).status_code==429
        assert len(calls)==3

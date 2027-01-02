"""Private Telegram command replies, with no network calls or real bot credentials."""
import pytest
from fastapi.testclient import TestClient

from app import main


class FakeCommandCache:
    def __init__(self): self.keys=set()
    async def set(self,key,value,**kwargs):
        if key in self.keys: return False
        self.keys.add(key); return True


@pytest.mark.parametrize("closed_beta", [False, True])
@pytest.mark.parametrize("command,expected", [
    ("/terms", ("Правила и приватность", "условия участия")),
    ("/privacy", ("Правила и приватность", "удаление персональных данных", "Поддержку AURA")),
    ("/paysupport", ("поддержка AURA, а не поддержка Telegram", "Покупки и возвраты", "Реальные платежи сейчас отключены")),
    ("/support", ("Поддержку AURA", "Покупки и возвраты")),
])
def test_support_commands_with_and_without_beta(monkeypatch, closed_beta, command, expected):
    calls=[]
    async def fake_tg(method, payload, timeout=5):
        calls.append((method,payload))
        return True
    async def no_external_limit(*args, **kwargs):
        return None

    monkeypatch.setattr(main.settings, "telegram_webhook_secret", "test-only-command-secret")
    monkeypatch.setattr(main.settings, "public_base_url", "")
    monkeypatch.setattr(main.settings, "payments_enabled", False)
    monkeypatch.setattr(main, "closed_beta_required", lambda:closed_beta)
    monkeypatch.setattr(main, "cache", FakeCommandCache())
    monkeypatch.setattr(main, "tg_call", fake_tg)
    monkeypatch.setattr(main, "enforce_sliding_window", no_external_limit)
    response=TestClient(main.app).post("/api/tg/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token":"test-only-command-secret"},
        json={"update_id":1,"message":{"chat":{"id":123,"type":"private"},"from":{"id":123,"is_bot":False},"text":command}})
    assert response.status_code==200
    assert len(calls)==1
    method,payload=calls[0]
    assert method=="sendMessage" and payload["chat_id"]==123
    assert all(fragment in payload["text"] for fragment in expected)


def test_bot_acks_duplicates_rate_limits_and_invalid_sender(monkeypatch):
    from fastapi import HTTPException
    calls=[]
    async def fake_tg(method,payload,timeout=5):
        calls.append(payload);return True
    async def clear(*args,**kwargs): pass
    async def limited(*args,**kwargs): raise HTTPException(429,"Rate limit exceeded")
    monkeypatch.setattr(main.settings,"telegram_webhook_secret","test-only-command-secret")
    monkeypatch.setattr(main.settings,"public_base_url","")
    monkeypatch.setattr(main,"cache",FakeCommandCache())
    monkeypatch.setattr(main,"tg_call",fake_tg)
    monkeypatch.setattr(main,"enforce_sliding_window",clear)
    client=TestClient(main.app)
    def post(update_id, sender, text="/privacy"):
        return client.post("/api/tg/webhook",headers={"X-Telegram-Bot-Api-Secret-Token":"test-only-command-secret"},
             json={"update_id":update_id,"message":{"chat":{"id":123,"type":"private"},"from":sender,"text":text}})
    person={"id":123,"is_bot":False}
    assert post(10,person).status_code==200
    assert post(10,person).status_code==200
    assert post(11,{"id":123,"is_bot":True}).status_code==200
    assert post(12,{"id":456,"is_bot":False}).status_code==200
    assert post(13,person,"/privacy@unrelatedbot").status_code==200
    assert len(calls)==1
    monkeypatch.setattr(main,"enforce_sliding_window",limited)
    assert post(14,person).status_code==200
    assert len(calls)==1

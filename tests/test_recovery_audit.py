import asyncio
from types import SimpleNamespace
from app import recovery_audit as r


def test_audit_disabled_or_monetization(monkeypatch):
    monkeypatch.setattr(r,"owner_chat",lambda *args:123)
    class Forbidden:
        async def set(self,*args,**kwargs):
            raise AssertionError("must not call Redis")
    for enabled,paid in ((False,False),(True,True)):
        s=SimpleNamespace(recovery_audit_enabled=enabled,payments_enabled=paid,market_payments_enabled=False,ai_sales_enabled=False,rewarded_enabled=False)
        asyncio.run(r.run_audit(s,None,Forbidden()))


def test_audit_wrong_environment(monkeypatch):
    monkeypatch.setattr(r,"owner_chat",lambda *args:None)
    asyncio.run(r.run_audit(SimpleNamespace(recovery_audit_enabled=True),None,None))

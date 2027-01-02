import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
import httpx
import pytest
from app import backup_delivery as b


def config(**overrides):
    return SimpleNamespace(**({"backup_delivery_enabled": True, "backup_redis_enabled": False, "backup_key_confirmed": True, "railway_environment_name": "production",
        "production_bot_sync_enabled": True, "aura_admin_ids": "123", "backup_telegram_chat_id": 123,
        "backup_age_recipient": "age1lvyvwawkr0mcnnnncaghunadrqkmuf9e6507x9y920xxpp866cnql7dp2z", "bot_token": "synthetic", "database_url": "synthetic"} | overrides))


@pytest.mark.parametrize("values", [{"backup_delivery_enabled": False}, {"backup_key_confirmed": False}, {"aura_admin_ids": "123,456"},
    {"backup_telegram_chat_id": 456}, {"backup_age_recipient": "secret-key"},
    {"production_bot_sync_enabled": False}])
def test_owner_fails_closed(values):
    assert b.owner_chat(config(**values), b.PRODUCTION_ENV) is None


def test_staging_disallowed():
    assert b.owner_chat(config(), "staging") is None
    assert b.owner_chat(config(), b.PRODUCTION_ENV) == 123


def test_private_chat_and_encrypted_file(tmp_path):
    archive = tmp_path / "synthetic.dump.age"
    archive.write_bytes(b"age-encryption.org/v1\nsynthetic")
    calls = []
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/getChat"):
            return httpx.Response(200, json={"ok": True, "result":{"id":123,"type":"private"}})
        assert b"synthetic.dump.age" in request.content
        assert b"age-encryption.org/v1" in request.content
        return httpx.Response(200, json={"ok":True,"result":{"chat":{"id":123}}})
    asyncio.run(b.send_archive(config(),123,archive,transport=httpx.MockTransport(handler)))
    assert len(calls) == 2


def test_group_or_wrong_chat_never_uploads(tmp_path):
    p = tmp_path / "test.age"
    p.write_bytes(b"age-encryption.org/v1\nsynthetic")
    for target in [{"id":123,"type":"group"}, {"id":456,"type":"private"}]:
        calls = []
        def handler(request):
            calls.append(request.url.path)
            return httpx.Response(200,json={"ok":True,"result":target})
        with pytest.raises(RuntimeError):
            asyncio.run(b.send_archive(config(),123,p,transport=httpx.MockTransport(handler)))
        assert len(calls) == 1


def test_plaintext_or_size_rejected(tmp_path, monkeypatch):
    p = tmp_path / "test.age"
    p.write_bytes(b"plaintext")
    with pytest.raises(RuntimeError):
        asyncio.run(b.send_archive(config(),123,p))
    p.write_bytes(b"age-encryption.org/v1\nsynthetic")
    monkeypatch.setattr(b,"MAX_BYTES",10)
    with pytest.raises(RuntimeError):
        asyncio.run(b.send_archive(config(),123,p))


def test_once_daily_and_disabled(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", b.PRODUCTION_ENV)
    class Cache:
        def __init__(self): self.d = {}
        async def set(self,k,v,nx=False,ex=None):
            if nx and k in self.d: return False
            self.d[k]=v
            return True
    cache = Cache()
    sent=[]
    async def send(s,c): sent.append(c)
    async def run():
        early=datetime(2027,1,2,2,tzinfo=timezone.utc)
        late=datetime(2027,1,2,4,tzinfo=timezone.utc)
        await b.backup_tick(config(),cache,early,deliver=send)
        await b.backup_tick(config(backup_delivery_enabled=False),cache,late,deliver=send)
        await b.backup_tick(config(),cache,late,deliver=send)
        await b.backup_tick(config(),cache,late,deliver=send)
    asyncio.run(run())
    assert sent==[123]
    assert "aura:backup:last-delivered" in cache.d


def test_age_recipient_checksum_and_encoding():
    key = config().backup_age_recipient
    assert b.valid_age_recipient(key)
    assert not b.valid_age_recipient(key[:-1] + ("q" if key[-1] != "q" else "p"))
    assert not b.valid_age_recipient("age1" + "a"*58)
    assert not b.valid_age_recipient("AGE-SECRET-KEY-1example")


def test_readiness_exposes_no_key_or_chat(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", b.PRODUCTION_ENV)
    class Cache:
        async def get(self, key): return None
    status = asyncio.run(b.backup_status(config(), Cache()))
    assert status["enabled"] and status["key_valid"] and status["key_confirmed"]
    assert set(status) == {"enabled","key_valid","key_confirmed","last_delivered","last_failed","max_bytes","redis_enabled","redis_last_delivered","redis_last_failed","postgres_health","redis_health"}


def test_redis_independent_daily_lock_and_postgres_failure(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", b.PRODUCTION_ENV)
    class Cache:
        def __init__(self): self.d = {}
        async def set(self,k,v,nx=False,ex=None):
            if nx and k in self.d: return False
            self.d[k] = v
            return True
    cache = Cache()
    sent = []
    async def pg(s,c):
        sent.append("pg")
        raise RuntimeError("synthetic")
    async def redis(s,c):
        sent.append("redis")
    async def run():
        now = datetime(2027,1,2,4,tzinfo=timezone.utc)
        await b.backup_tick(config(),cache,now,deliver=pg,deliver_redis=redis)
        await b.backup_tick(config(backup_redis_enabled=True),cache,now,deliver=pg,deliver_redis=redis)
        await b.backup_tick(config(backup_redis_enabled=True),cache,now,deliver=pg,deliver_redis=redis)
    asyncio.run(run())
    assert sent == ["pg","redis"]
    assert "aura:backup:last-failed" in cache.d
    assert "aura:backup:last-redis-delivered" in cache.d

def test_delivery_deadline():
    now = datetime(2027,1,2,5,tzinfo=timezone.utc)
    assert b.delivery_health(True, "2027-01-02T03:00:00+00:00", now) == "ok"
    assert b.delivery_health(True, "2027-01-01T03:00:00+00:00", now) == "overdue"
    assert b.delivery_health(True, "2027-01-02T06:00:00+00:00", now) == "overdue"
    assert b.delivery_health(True, "2027-01-02T03:00:00", now) == "overdue"
    assert b.delivery_health(True, None, now.replace(hour=4)) == "pending"
    assert b.delivery_health(False, None, now) == "disabled"


def test_monitor_warns_once_per_kind_per_day(monkeypatch, caplog):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", b.PRODUCTION_ENV)
    class Cache:
        def __init__(self): self.d = {}
        async def get(self,k): return self.d.get(k)
        async def set(self,k,v,nx=False,ex=None):
            if nx and k in self.d: return False
            self.d[k] = v
            return True
    cache = Cache()
    async def run():
        now = datetime(2027,1,2,5,tzinfo=timezone.utc)
        await b.monitor_delivery(config(backup_redis_enabled=True),cache,now)
        await b.monitor_delivery(config(backup_redis_enabled=True),cache,now)
    asyncio.run(run())
    assert caplog.text.count("AURA_BACKUP_OVERDUE kind=postgres") == 1
    assert caplog.text.count("AURA_BACKUP_OVERDUE kind=redis") == 1

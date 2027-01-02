import asyncio
import base64
import json
import os
import subprocess
import time
import pytest
from redis.asyncio import Redis
from app import redis_backup as r


def manifest(entries):
    return json.dumps({"format":r.FORMAT,"entries":entries}).encode()


def entry(key="aura:referral:123", value=b"synthetic", expiry=0):
    return {"key":key,"value":base64.b64encode(value).decode(),"expires_at_ms":expiry}


@pytest.mark.parametrize("entries", [
    [entry("session:123")], [entry("aura:referral:123:bad")], [entry(),entry()],
    [entry(value=b"x"*(r.MAX_VALUE+1))], [entry(expiry=-1)], [entry(expiry=True)],
    [{**entry(),"value":"!!!!"}], [entry("aura:backup:last-delivered")],
    [entry("test:wallet:123")],
])
def test_reject_unsafe_manifest(entries):
    with pytest.raises(ValueError):
        r.validate(manifest(entries))


def test_valid_records():
    assert r.validate(manifest([entry(value=b"\x00\xff")])) == [("aura:referral:123",b"\x00\xff",0)]
    assert r.validate(manifest([])) == []


@pytest.mark.skipif(os.getenv("AURA_INTEGRATION") != "1", reason="isolated CI Redis only")
def test_real_encrypted_backup_and_restore(tmp_path):
    # Fixed test-only loopback addresses. Never connect to production or staging.
    assert os.getenv("REDIS_URL") == "redis://localhost:6379/0"
    async def run():
        source = Redis.from_url("redis://127.0.0.1:6379/14")
        target = Redis.from_url("redis://127.0.0.1:6379/15")
        keys = ["aura:referral:123","creator:review:456","session:123","test:wallet:123","aura:acquisition:999"]
        try:
            assert await source.dbsize() == 0 and await target.dbsize() == 0
            await source.set(keys[0],b"referral",px=120000)
            await source.set(keys[1],b"\x00\xff")
            await source.set(keys[2],b"never archive")
            await source.set(keys[3],b"never archive")
            await source.set(keys[4],b"expired",px=20)
            await asyncio.sleep(.05)
            data = await r.snapshot(source)
            identity = tmp_path / "identity"
            subprocess.run(["age-keygen","-o",str(identity)],check=True,capture_output=True)
            recipient = subprocess.check_output(["age-keygen","-y",str(identity)],text=True).strip()
            archive = await r.encrypt(data,recipient,tmp_path)
            assert archive.read_bytes().startswith(b"age-encryption.org/v1")
            assert archive.stat().st_mode & 0o077 == 0
            decrypted = subprocess.check_output(["age","-d","-i",str(identity),str(archive)])
            assert decrypted == data
            records = r.validate(decrypted)
            assert len(records) == 2
            # Restore only to the empty, disposable target. No flush or overwrite.
            for key,value,expiry in records:
                if expiry and expiry <= int(time.time()*1000):
                    continue
                kwargs = {"pxat":expiry} if expiry else {}
                assert await target.set(key,value,nx=True,**kwargs)
            assert await target.get(keys[0]) == b"referral"
            assert await target.get(keys[1]) == b"\x00\xff"
            assert 0 < await target.pttl(keys[0]) <= await source.pttl(keys[0])+100
            assert await target.pttl(keys[1]) == -1
            assert await target.dbsize() == 2
            assert not await target.set(keys[0],b"overwrite",nx=True)
            # Reject unexpected types and oversized values rather than truncating.
            await source.rpush(keys[4],b"bad")
            with pytest.raises(Exception):
                await r.snapshot(source)
            await source.delete(keys[4])
            await source.set(keys[4],b"x"*(r.MAX_VALUE+1))
            with pytest.raises(Exception):
                await r.snapshot(source)
        finally:
            # No cleanup needed: CI destroys the disposable Redis service.
            await source.aclose()
            await target.aclose()
    asyncio.run(run())
